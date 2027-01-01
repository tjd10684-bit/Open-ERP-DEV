/// The app's own check of a shop server certificate against the pinned shop authority.
///
/// Flutter's TLS library (BoringSSL) refuses any certificate authority that limits itself to IP
/// addresses ("name constraints"), and the shop authority made by packaging/linux/make-certificates.sh
/// does exactly that, so that it can vouch only for private addresses. When BoringSSL refuses a
/// certificate, the client runs this check instead: the server's certificate must be signed by the
/// pinned authority, made for this address, in date, and within the authority's own limits. The TLS
/// handshake still requires the server to prove it holds the certificate's key. Anything this
/// doesn't understand is refused.
library;

import 'dart:io';
import 'dart:typed_data';

import 'package:pointycastle/export.dart';

import 'certificates.dart';

enum CertificateProblem {
  /// Not signed by the shop authority, outside its limits, or not understood.
  untrusted,

  /// Signed by the shop authority, but for a different address.
  wrongAddress,

  /// Not valid today.
  outOfDate,
}

const _basicConstraints = '2.5.29.19';
const _keyUsage = '2.5.29.15';
const _extendedKeyUsage = '2.5.29.37';
const _subjectAltName = '2.5.29.17';
const _nameConstraints = '2.5.29.30';
const _serverAuth = '1.3.6.1.5.5.7.3.1';
const _anyExtendedKeyUsage = '2.5.29.37.0';
const _rsaEncryption = '1.2.840.113549.1.1.1';
const _ecPublicKey = '1.2.840.10045.2.1';
const _ecCurves = {'1.2.840.10045.3.1.7': 'prime256v1', '1.3.132.0.34': 'secp384r1'};
const _ecdsaSignatures = {'1.2.840.10045.4.3.2': 'SHA-256', '1.2.840.10045.4.3.3': 'SHA-384'};
const _rsaSignatures = {
  '1.2.840.113549.1.1.11': ('0609608648016503040201', 'SHA-256'),
  '1.2.840.113549.1.1.12': ('0609608648016503040202', 'SHA-384'),
  '1.2.840.113549.1.1.13': ('0609608648016503040203', 'SHA-512'),
};

const _sequence = 0x30;
const _dnsName = 0x82;
const _ipAddress = 0x87;

class _Der {
  _Der(this.tag, this.source, this.start, this.contentStart, this.end);

  final int tag;
  final Uint8List source;
  final int start;
  final int contentStart;
  final int end;

  Uint8List get content => Uint8List.sublistView(source, contentStart, end);
  Uint8List get encoded => Uint8List.sublistView(source, start, end);
  List<_Der> get children => _readAll(source, contentStart, end);

  static _Der read(Uint8List source, int offset, int limit) {
    if (offset + 2 > limit) {
      throw const FormatException('truncated');
    }
    final tag = source[offset];
    if (tag & 0x1f == 0x1f) {
      throw const FormatException('unsupported tag');
    }
    var length = source[offset + 1];
    var position = offset + 2;
    if (length & 0x80 != 0) {
      final count = length & 0x7f;
      if (count == 0 || count > 4 || position + count > limit || source[position] == 0) {
        throw const FormatException('bad length');
      }
      length = 0;
      for (var index = 0; index < count; index++) {
        length = length << 8 | source[position++];
      }
      if (length < 0x80) {
        throw const FormatException('bad length');
      }
    }
    if (position + length > limit) {
      throw const FormatException('truncated');
    }
    return _Der(tag, source, offset, position, position + length);
  }

  static List<_Der> _readAll(Uint8List source, int start, int end) {
    final items = <_Der>[];
    var offset = start;
    while (offset < end) {
      final item = read(source, offset, end);
      items.add(item);
      offset = item.end;
    }
    return items;
  }

  static _Der whole(Uint8List source) {
    final item = read(source, 0, source.length);
    if (item.end != source.length || item.tag != _sequence) {
      throw const FormatException('not a certificate');
    }
    return item;
  }

  _Der expect(int expected) {
    if (tag != expected) {
      throw const FormatException('unexpected element');
    }
    return this;
  }

  String get oid {
    expect(0x06);
    final bytes = content;
    if (bytes.isEmpty) {
      throw const FormatException('bad object identifier');
    }
    final parts = <int>[bytes[0] ~/ 40, bytes[0] % 40];
    var value = 0;
    for (final byte in bytes.skip(1)) {
      value = value << 7 | (byte & 0x7f);
      if (byte & 0x80 == 0) {
        parts.add(value);
        value = 0;
      }
    }
    return parts.join('.');
  }

  BigInt get unsigned {
    expect(0x02);
    var value = BigInt.zero;
    for (final byte in content) {
      value = value << 8 | BigInt.from(byte);
    }
    return value;
  }

  /// A BIT STRING's bytes; refuses unused bits except where [allowUnused] (key usage flags).
  Uint8List bits({bool allowUnused = false}) {
    expect(0x03);
    final bytes = content;
    if (bytes.isEmpty || (!allowUnused && bytes[0] != 0)) {
      throw const FormatException('bad bit string');
    }
    return Uint8List.sublistView(bytes, 1);
  }

  DateTime get time {
    final text = String.fromCharCodes(content);
    final match = switch (tag) {
      0x17 => RegExp(r'^(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})Z$').firstMatch(text),
      0x18 => RegExp(r'^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})Z$').firstMatch(text),
      _ => null,
    };
    if (match == null) {
      throw const FormatException('bad time');
    }
    final values = [for (var index = 1; index <= 6; index++) int.parse(match.group(index)!)];
    final year = tag == 0x17 ? (values[0] >= 50 ? 1900 + values[0] : 2000 + values[0]) : values[0];
    return DateTime.utc(year, values[1], values[2], values[3], values[4], values[5]);
  }
}

class _Extension {
  const _Extension(this.critical, this.value);

  final bool critical;
  final _Der value;
}

class _Certificate {
  _Certificate._(this.tbs, this.signatureAlgorithm, this.signature, this.issuer, this.subject, this.notBefore,
      this.notAfter, this.publicKey, this.extensions);

  factory _Certificate.parse(Uint8List der) {
    final parts = _Der.whole(der).children;
    if (parts.length != 3) {
      throw const FormatException('not a certificate');
    }
    final tbs = parts[0].expect(_sequence);
    final outerAlgorithm = parts[1].expect(_sequence);
    final fields = tbs.children;
    var index = 0;
    if (fields.isNotEmpty && fields[0].tag == 0xa0) {
      final version = fields[0].children.single.unsigned;
      if (version != BigInt.two) {
        throw const FormatException('not a version 3 certificate');
      }
      index++;
    } else {
      throw const FormatException('not a version 3 certificate');
    }
    fields[index++].expect(0x02);
    final innerAlgorithm = fields[index++].expect(_sequence);
    if (!_same(innerAlgorithm.encoded, outerAlgorithm.encoded)) {
      throw const FormatException('signature algorithms differ');
    }
    final issuer = fields[index++].expect(_sequence);
    final validity = fields[index++].expect(_sequence).children;
    final subject = fields[index++].expect(_sequence);
    final publicKey = fields[index++].expect(_sequence);
    final extensions = <String, _Extension>{};
    for (; index < fields.length; index++) {
      if (fields[index].tag != 0xa3) {
        continue; // issuerUniqueID / subjectUniqueID carry no trust.
      }
      for (final extension in fields[index].children.single.expect(_sequence).children) {
        final items = extension.expect(_sequence).children;
        final critical = items.length == 3 && items[1].tag == 0x01 && items[1].content.length == 1 && items[1].content[0] != 0;
        final id = items[0].oid;
        if (extensions.containsKey(id)) {
          throw const FormatException('repeated extension');
        }
        final value = items.last.expect(0x04).content;
        extensions[id] = _Extension(critical, _Der.read(value, 0, value.length));
      }
    }
    if (validity.length != 2) {
      throw const FormatException('bad validity');
    }
    return _Certificate._(tbs, outerAlgorithm.children.first.oid, parts[2].bits(), issuer.encoded, subject.encoded,
        validity[0].time, validity[1].time, publicKey, extensions);
  }

  final _Der tbs;
  final String signatureAlgorithm;
  final Uint8List signature;
  final Uint8List issuer;
  final Uint8List subject;
  final DateTime notBefore;
  final DateTime notAfter;
  final _Der publicKey;
  final Map<String, _Extension> extensions;

  bool inDate(DateTime now) => !now.isBefore(notBefore) && !now.isAfter(notAfter);

  bool understands(Set<String> handled) =>
      extensions.entries.every((entry) => !entry.value.critical || handled.contains(entry.key));

  bool? get isAuthority {
    final extension = extensions[_basicConstraints];
    if (extension == null) {
      return null;
    }
    final items = extension.value.expect(_sequence).children;
    return items.isNotEmpty && items[0].tag == 0x01 && items[0].content.length == 1 && items[0].content[0] != 0;
  }

  /// Key usage bit [bit] (0 = digitalSignature, 5 = keyCertSign); true when the extension is absent.
  bool allowsKeyUsage(int bit) {
    final extension = extensions[_keyUsage];
    if (extension == null) {
      return true;
    }
    final flags = extension.value.bits(allowUnused: true);
    return flags.length > bit ~/ 8 && flags[bit ~/ 8] & (0x80 >> (bit % 8)) != 0;
  }

  bool get allowsServerAuth {
    final extension = extensions[_extendedKeyUsage];
    if (extension == null) {
      return true;
    }
    final purposes = extension.value.expect(_sequence).children.map((item) => item.oid);
    return purposes.contains(_serverAuth) || purposes.contains(_anyExtendedKeyUsage);
  }

  List<_Der> get alternativeNames => extensions[_subjectAltName]?.value.expect(_sequence).children ?? const [];
}

bool _same(Uint8List a, Uint8List b) {
  if (a.length != b.length) {
    return false;
  }
  var difference = 0;
  for (var index = 0; index < a.length; index++) {
    difference |= a[index] ^ b[index];
  }
  return difference == 0;
}

class _Subtrees {
  final ips = <(Uint8List, Uint8List)>[];
  final dns = <String>[];

  bool get isEmpty => ips.isEmpty && dns.isEmpty;
}

bool _ipWithin(Uint8List address, (Uint8List, Uint8List) subtree) {
  final (base, mask) = subtree;
  if (base.length != address.length) {
    return false;
  }
  for (var index = 0; index < address.length; index++) {
    if (address[index] & mask[index] != base[index] & mask[index]) {
      return false;
    }
  }
  return true;
}

bool _dnsWithin(String name, String base) {
  final host = name.toLowerCase();
  final limit = base.toLowerCase();
  return limit.isEmpty || host == limit || host.endsWith('.$limit');
}

/// The pinned shop authority, parsed once, that checks a server's certificate.
class PinnedAuthority {
  PinnedAuthority._(this._authority, this._publicKey, this._permitted, this._excluded);

  /// Null when the authority isn't one this check understands; such a server is then refused.
  static PinnedAuthority? tryParse(String pem) {
    try {
      final authority = _Certificate.parse(certificateDer(pem));
      if (authority.isAuthority != true ||
          !authority.allowsKeyUsage(5) ||
          !authority.allowsServerAuth ||
          !authority.understands({_basicConstraints, _keyUsage, _extendedKeyUsage, _nameConstraints, _subjectAltName})) {
        return null;
      }
      final info = authority.publicKey.children;
      if (info.length != 2) {
        return null;
      }
      final algorithm = info[0].expect(_sequence).children;
      final key = info[1].bits();
      final PublicKey publicKey;
      if (algorithm.first.oid == _rsaEncryption) {
        final numbers = _Der.read(key, 0, key.length).expect(_sequence).children;
        if (numbers.length != 2) {
          return null;
        }
        publicKey = RSAPublicKey(numbers[0].unsigned, numbers[1].unsigned);
      } else if (algorithm.first.oid == _ecPublicKey && algorithm.length == 2 && _ecCurves.containsKey(algorithm[1].oid)) {
        final domain = ECDomainParameters(_ecCurves[algorithm[1].oid]!);
        publicKey = ECPublicKey(domain.curve.decodePoint(key), domain);
      } else {
        return null;
      }
      final permitted = _Subtrees();
      final excluded = _Subtrees();
      final constraints = authority.extensions[_nameConstraints];
      if (constraints != null) {
        for (final group in constraints.value.expect(_sequence).children) {
          final target = switch (group.tag) {
            0xa0 => permitted,
            0xa1 => excluded,
            _ => throw const FormatException('bad name constraints'),
          };
          for (final subtree in group.children) {
            final items = subtree.expect(_sequence).children;
            if (items.length != 1) {
              return null; // Minimum and maximum aren't used by shop authorities.
            }
            final base = items.single;
            if (base.tag == _ipAddress && (base.content.length == 8 || base.content.length == 32)) {
              final half = base.content.length ~/ 2;
              target.ips.add((Uint8List.sublistView(base.content, 0, half), Uint8List.sublistView(base.content, half)));
            } else if (base.tag == _dnsName) {
              target.dns.add(String.fromCharCodes(base.content));
            } else {
              return null;
            }
          }
        }
      }
      return PinnedAuthority._(authority, publicKey, permitted, excluded);
    } on FormatException {
      return null;
    } on StateError {
      return null;
    } on RangeError {
      return null;
    } on ArgumentError {
      return null;
    }
  }

  final _Certificate _authority;
  final PublicKey _publicKey;
  final _Subtrees _permitted;
  final _Subtrees _excluded;

  /// Null when [certificate] (DER) is a server certificate for [host] that this authority vouches for today.
  CertificateProblem? check(Uint8List certificate, String host, DateTime now) {
    final _Certificate server;
    try {
      server = _Certificate.parse(certificate);
    } on FormatException {
      return CertificateProblem.untrusted;
    } on StateError {
      return CertificateProblem.untrusted;
    } on RangeError {
      return CertificateProblem.untrusted;
    }
    try {
      if (!_same(server.issuer, _authority.subject) || !_signedByAuthority(server)) {
        return CertificateProblem.untrusted;
      }
      if (server.isAuthority == true ||
          !server.allowsKeyUsage(0) ||
          !server.allowsServerAuth ||
          !server.understands({_basicConstraints, _keyUsage, _extendedKeyUsage, _subjectAltName})) {
        return CertificateProblem.untrusted;
      }
      final names = server.alternativeNames;
      if (names.isEmpty || !names.every(_withinLimits)) {
        return CertificateProblem.untrusted;
      }
      if (!server.inDate(now.toUtc()) || !_authority.inDate(now.toUtc())) {
        return CertificateProblem.outOfDate;
      }
      return names.any((name) => _names(name, host)) ? null : CertificateProblem.wrongAddress;
    } on FormatException {
      return CertificateProblem.untrusted;
    } on StateError {
      return CertificateProblem.untrusted;
    } on RangeError {
      return CertificateProblem.untrusted;
    }
  }

  bool _signedByAuthority(_Certificate server) {
    Digest digest(String name) => switch (name) {
          'SHA-256' => SHA256Digest(),
          'SHA-384' => SHA384Digest(),
          _ => SHA512Digest(),
        };
    final key = _publicKey;
    try {
      if (key is RSAPublicKey) {
        final algorithm = _rsaSignatures[server.signatureAlgorithm];
        if (algorithm == null) {
          return false;
        }
        final signer = RSASigner(digest(algorithm.$2), algorithm.$1)..init(false, PublicKeyParameter<RSAPublicKey>(key));
        return signer.verifySignature(server.tbs.encoded, RSASignature(server.signature));
      }
      if (key is ECPublicKey) {
        final algorithm = _ecdsaSignatures[server.signatureAlgorithm];
        if (algorithm == null) {
          return false;
        }
        final numbers = _Der.read(server.signature, 0, server.signature.length).expect(_sequence).children;
        if (numbers.length != 2) {
          return false;
        }
        final signer = ECDSASigner(digest(algorithm))..init(false, PublicKeyParameter<ECPublicKey>(key));
        return signer.verifySignature(server.tbs.encoded, ECSignature(numbers[0].unsigned, numbers[1].unsigned));
      }
      return false;
    } on ArgumentError {
      return false;
    }
  }

  bool _withinLimits(_Der name) {
    switch (name.tag) {
      case _ipAddress:
        final address = name.content;
        if (_excluded.ips.any((subtree) => _ipWithin(address, subtree))) {
          return false;
        }
        // Limits of the IP kind apply only to IP addresses (RFC 5280); none of that kind means any address.
        return _permitted.ips.isEmpty || _permitted.ips.any((subtree) => _ipWithin(address, subtree));
      case _dnsName:
        final text = String.fromCharCodes(name.content);
        if (_excluded.dns.any((base) => _dnsWithin(text, base))) {
          return false;
        }
        return _permitted.dns.isEmpty || _permitted.dns.any((base) => _dnsWithin(text, base));
      default:
        // Another kind of name can't be checked against the limits, so only an unlimited authority allows it.
        return _permitted.isEmpty && _excluded.isEmpty;
    }
  }

  static bool _names(_Der name, String host) {
    final address = InternetAddress.tryParse(host);
    if (address != null) {
      return name.tag == _ipAddress && _same(name.content, address.rawAddress);
    }
    return name.tag == _dnsName && String.fromCharCodes(name.content).toLowerCase() == host.toLowerCase();
  }
}
