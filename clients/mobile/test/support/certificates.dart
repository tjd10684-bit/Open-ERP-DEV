import 'dart:io';

/// Test certificate authorities and server certificates made with openssl, like erp_api_testkit.
class TestCertificates {
  TestCertificates(this.folder);

  final Directory folder;

  String file(String name) => '${folder.path}${Platform.pathSeparator}$name';
  String read(String name) => File(file(name)).readAsStringSync();

  /// The shop's authority and the other one an impostor would use.
  String get shopAuthority => read('shop-ca.crt');
  String get otherAuthority => read('other-ca.crt');

  SecurityContext serverContext(String name) => SecurityContext()
    ..useCertificateChain(file('$name.pem'))
    ..usePrivateKey(file('$name-key.pem'));
}

const _caConfig = '''
[req]
distinguished_name = subject
x509_extensions = ca
prompt = no
[subject]
CN = {name}
[ca]
basicConstraints = critical, CA:TRUE, pathlen:0
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
''';

const _serverConfig = '''
[req]
distinguished_name = subject
prompt = no
[subject]
CN = Test server
[server]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = serverAuth
subjectAltName = IP:{address}
''';

String? findOpenssl() {
  final name = Platform.isWindows ? 'openssl.exe' : 'openssl';
  for (final folder in (Platform.environment['PATH'] ?? '').split(Platform.isWindows ? ';' : ':')) {
    if (folder.isNotEmpty && File('$folder${Platform.pathSeparator}$name').existsSync()) {
      return '$folder${Platform.pathSeparator}$name';
    }
  }
  if (Platform.isWindows) {
    final git = '${Platform.environment['ProgramFiles'] ?? r'C:\Program Files'}\\Git';
    for (final path in ['$git\\usr\\bin\\openssl.exe', '$git\\mingw64\\bin\\openssl.exe']) {
      if (File(path).existsSync()) {
        return path;
      }
    }
  }
  return null;
}

/// Shop and other authorities; `shop-server` (127.0.0.1) and `wrong-address` (127.0.0.2) from the shop
/// authority, `other-server` (127.0.0.1) from the other one. Null when openssl isn't installed.
TestCertificates? makeCertificates() {
  final openssl = findOpenssl();
  if (openssl == null) {
    return null;
  }
  final folder = Directory.systemTemp.createTempSync('open-erp-mobile-tls-');
  void run(List<String> arguments) {
    // Relative paths and config files only, so Git for Windows' openssl reads them unchanged.
    final result = Process.runSync(openssl, arguments, workingDirectory: folder.path);
    if (result.exitCode != 0) {
      throw StateError('openssl ${arguments.first} failed: ${result.stderr}');
    }
  }

  const key = ['-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1', '-nodes'];
  for (final name in ['shop', 'other']) {
    File('${folder.path}/$name-ca.cnf').writeAsStringSync(_caConfig.replaceAll('{name}', 'Test $name CA'));
    run(['req', '-x509', '-new', ...key, '-sha256', '-days', '30', '-config', '$name-ca.cnf',
      '-keyout', '$name-ca-key.pem', '-out', '$name-ca.crt']);
  }
  for (final (name, authority, address) in [
    ('shop-server', 'shop', '127.0.0.1'),
    ('wrong-address', 'shop', '127.0.0.2'),
    ('other-server', 'other', '127.0.0.1'),
  ]) {
    File('${folder.path}/$name.cnf').writeAsStringSync(_serverConfig.replaceAll('{address}', address));
    run(['req', '-new', ...key, '-config', '$name.cnf', '-keyout', '$name-key.pem', '-out', '$name.csr']);
    run(['x509', '-req', '-sha256', '-days', '30', '-in', '$name.csr', '-CA', '$authority-ca.crt',
      '-CAkey', '$authority-ca-key.pem', '-set_serial', '1', '-extfile', '$name.cnf', '-extensions', 'server',
      '-out', '$name.pem']);
  }
  return TestCertificates(folder);
}

/// Authorities made like packaging/linux/make-certificates.sh (RSA, limited to private IP addresses),
/// which Flutter's TLS library refuses, so the app's own check decides:
///
/// * `shop`: limited to 127.x and 192.168.x; `narrow`: limited to 10.x; `rogue`: like `shop`, another key.
/// * Servers from `shop`: `shop-server` (127.0.0.1), `shop-wrong-address` (127.0.0.2),
///   `shop-as-authority` (marked as an authority), `shop-unknown-critical` (an extension it can't read).
/// * `narrow-server` and `rogue-server` (127.0.0.1) from their own authority.
TestCertificates? makeShopCertificates() {
  final openssl = findOpenssl();
  if (openssl == null) {
    return null;
  }
  final folder = Directory.systemTemp.createTempSync('open-erp-mobile-shop-tls-');
  void run(List<String> arguments) {
    final result = Process.runSync(openssl, arguments, workingDirectory: folder.path);
    if (result.exitCode != 0) {
      throw StateError('openssl ${arguments.first} failed: ${result.stderr}');
    }
  }

  const key = ['-newkey', 'rsa:2048', '-nodes'];
  for (final (name, limits) in [
    ('shop', 'permitted;IP:127.0.0.0/255.0.0.0, permitted;IP:192.168.0.0/255.255.0.0, permitted;DNS:invalid'),
    ('narrow', 'permitted;IP:10.0.0.0/255.0.0.0, permitted;DNS:invalid'),
    ('rogue', 'permitted;IP:127.0.0.0/255.0.0.0, permitted;DNS:invalid'),
  ]) {
    File('${folder.path}/$name-ca.cnf').writeAsStringSync('''
[req]
distinguished_name = subject
x509_extensions = ca
prompt = no
[subject]
CN = Open ERP shop CA ($name)
[ca]
basicConstraints = critical, CA:TRUE, pathlen:0
keyUsage = critical, keyCertSign, cRLSign
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
nameConstraints = critical, $limits
''');
    run(['req', '-x509', '-new', ...key, '-sha256', '-days', '30', '-config', '$name-ca.cnf',
      '-keyout', '$name-ca-key.pem', '-out', '$name-ca.crt']);
  }
  for (final (name, authority, address, extra) in [
    ('shop-server', 'shop', '127.0.0.1', ''),
    ('shop-wrong-address', 'shop', '127.0.0.2', ''),
    ('shop-as-authority', 'shop', '127.0.0.1', 'authority'),
    ('shop-unknown-critical', 'shop', '127.0.0.1', '1.2.3.4 = critical, ASN1:NULL'),
    ('narrow-server', 'narrow', '127.0.0.1', ''),
    ('rogue-server', 'rogue', '127.0.0.1', ''),
  ]) {
    final constraints = extra == 'authority' ? 'critical, CA:TRUE' : 'critical, CA:FALSE';
    File('${folder.path}/$name.cnf').writeAsStringSync('''
[req]
distinguished_name = subject
prompt = no
[subject]
CN = Open ERP server
[server]
basicConstraints = $constraints
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = IP:$address
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
${extra == 'authority' ? '' : extra}
''');
    run(['req', '-new', ...key, '-config', '$name.cnf', '-keyout', '$name-key.pem', '-out', '$name.csr']);
    run(['x509', '-req', '-sha256', '-days', '30', '-in', '$name.csr', '-CA', '$authority-ca.crt',
      '-CAkey', '$authority-ca-key.pem', '-set_serial', '1', '-extfile', '$name.cnf', '-extensions', 'server',
      '-out', '$name.pem']);
  }
  return TestCertificates(folder);
}