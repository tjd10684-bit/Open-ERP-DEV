/// The Open ERP API over HTTPS, trusting only the shop's own certificate authority.
///
/// Every request names this app's API contract, like the desktop's `erp_api.client.ApiClient`, so a
/// server too old or too new for the app refuses it with a message saying which side to update.
library;

import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:crypto/crypto.dart';

import 'certificate_check.dart';
import 'certificates.dart';
import 'connection_code.dart';

export 'certificate_check.dart' show CertificateProblem;

const contractHeader = 'X-Open-ERP-Contract';

/// Raise with the server's `erp_api.compatibility.CONTRACT` when the app starts relying on something new.
const clientContract = 2;

const mismatch =
    "The server's certificate doesn't match the connection code. Don't sign in; tell your administrator. "
    'Check that the code was scanned or copied completely and that it is for this server.';

class ApiException implements Exception {
  const ApiException(this.message, {this.status, this.kind, this.detail, this.cause});

  final String message;

  /// The HTTP status, or null when the server could not be reached.
  final int? status;

  /// The server's `error` name, such as `stale` or `already_attached`, when it gives one.
  final String? kind;
  final Object? detail;
  final Object? cause;

  @override
  String toString() => message;
}

/// Checking a connection code failed; [step] is `reach` (the server) or `certificate`.
class ConnectionCheckFailed extends ApiException {
  const ConnectionCheckFailed(this.step, super.message, {super.status});

  final String step;
}

class Account {
  const Account({
    required this.id,
    required this.username,
    required this.employeeName,
    required this.isAdmin,
    required this.roles,
    required this.modules,
    required this.permissions,
  });

  factory Account.fromJson(Object? data) {
    if (data is! Map || data['id'] is! String || data['username'] is! String) {
      throw const ApiException('The server returned an invalid user identity.');
    }
    List<String> strings(Object? value) => value is List ? value.whereType<String>().toList() : const [];
    final roles = data['roles'];
    return Account(
      id: data['id'] as String,
      username: data['username'] as String,
      employeeName: data['employee_name'] is String ? data['employee_name'] as String : '',
      isAdmin: data['is_admin'] == true,
      roles: roles is List ? [for (final role in roles) if (role is Map && role['name'] is String) role['name'] as String] : const [],
      modules: strings(data['modules']).toSet(),
      permissions: strings(data['permissions']).toSet(),
    );
  }

  final String id;
  final String username;
  final String employeeName;
  final bool isAdmin;
  final List<String> roles;

  /// The desktop screens (module ids) this account may open on the server.
  final Set<String> modules;
  final Set<String> permissions;

  String get displayName => employeeName.isNotEmpty ? employeeName : username;
  bool get hasRole => roles.isNotEmpty;
  bool opensAny(Iterable<String> screens) => screens.any(modules.contains);
}

class ApiClient {
  /// A client that trusts [authorityPem] alone, never the phone's own list of certificates.
  ///
  /// Flutter's TLS library refuses shop authorities limited to private IP addresses, so a certificate it
  /// refuses gets the app's own check against the same authority ([PinnedAuthority]).
  ApiClient(this.server, String authorityPem, {this.timeout = const Duration(seconds: 20), DateTime Function()? now})
      : _http = HttpClient(
          context: SecurityContext(withTrustedRoots: false)..setTrustedCertificatesBytes(utf8.encode(authorityPem)),
        ) {
    final authority = PinnedAuthority.tryParse(authorityPem);
    final clock = now ?? DateTime.now;
    _http
      ..connectionTimeout = timeout
      ..idleTimeout = idleTimeout
      ..badCertificateCallback = (certificate, host, port) {
        final problem =
            authority == null ? CertificateProblem.untrusted : authority.check(certificate.der, host, clock());
        _certificateProblem = problem;
        return problem == null;
      };
  }

  /// Accepts any certificate; used only to download the authority before checking it.
  ApiClient._unchecked(this.server, {required this.timeout}) : _http = HttpClient() {
    _http
      ..connectionTimeout = timeout
      ..idleTimeout = idleTimeout
      ..badCertificateCallback = (certificate, host, port) => true;
  }

  /// How long an unused connection is kept for the next request. The server (Uvicorn) closes connections
  /// idle for 5 seconds, and sending on one it has closed fails, so the app lets go of them first.
  static const idleTimeout = Duration(seconds: 3);

  final String server;
  final Duration timeout;
  final HttpClient _http;
  String? _token;

  /// Why the last server certificate was refused, for the message.
  CertificateProblem? _certificateProblem;

  bool get signedIn => _token != null;

  Future<Object?> request(String method, String path, {Object? body, Map<String, String>? query}) async {
    final (status, _, bytes) = await _exchange(method, path, body: body, query: query, limit: _jsonLimit);
    final text = utf8.decode(bytes, allowMalformed: true);
    if (status >= 300) {
      throw _refusal(status, text);
    }
    if (status == 204 || text.isEmpty) {
      return null;
    }
    try {
      return jsonDecode(text);
    } on FormatException catch (error) {
      throw ApiException('The server returned an unreadable answer.', status: status, cause: error);
    }
  }

  /// A file from the shop's document folder, checked against the fingerprint the server sends with it.
  Future<Uint8List> download(String documentPath) async {
    final (status, headers, bytes) =
        await _exchange('GET', '/v1/files/content', query: {'path': documentPath}, limit: _fileLimit);
    if (status >= 300) {
      throw _refusal(status, utf8.decode(bytes, allowMalformed: true));
    }
    final expected = headers.value('x-content-sha256');
    if (expected != null && sha256.convert(bytes).toString() != expected.toLowerCase()) {
      throw const ApiException('The file arrived damaged. Try again.');
    }
    return bytes;
  }

  /// Add a file to the document folder; the server gives a taken name a number instead of replacing it.
  /// Returns the saved path and its version (sha256).
  Future<(String, String)> addFile(String documentPath, List<int> content) =>
      _sendFile('POST', documentPath, content, const {});

  /// Send back a changed file; the server refuses (412) if it changed since [version].
  Future<(String, String)> replaceFile(String documentPath, List<int> content, String version) =>
      _sendFile('PUT', documentPath, content, {HttpHeaders.ifMatchHeader: '"$version"'});

  Future<(String, String)> _sendFile(String method, String documentPath, List<int> content, Map<String, String> headers) async {
    final (status, _, bytes) = await _exchange(
      method,
      '/v1/files/content',
      query: {'path': documentPath},
      file: content,
      headers: {...headers, 'X-Content-SHA256': sha256.convert(content).toString()},
      limit: _jsonLimit,
    );
    final text = utf8.decode(bytes, allowMalformed: true);
    if (status >= 300) {
      throw _refusal(status, text);
    }
    final data = text.isEmpty ? null : jsonDecode(text);
    if (data is! Map || data['path'] is! String || data['sha256'] is! String) {
      throw ApiException('The server returned an invalid file save.', status: status);
    }
    return (data['path'] as String, data['sha256'] as String);
  }

  static const _jsonLimit = 32 * 1024 * 1024;
  static const _fileLimit = 200 * 1024 * 1024;

  Future<(int, HttpHeaders, Uint8List)> _exchange(
    String method,
    String path, {
    Object? body,
    List<int>? file,
    Map<String, String> headers = const {},
    Map<String, String>? query,
    required int limit,
  }) async {
    try {
      return await _attempt(method, path, body: body, file: file, headers: headers, query: query, limit: limit);
    } on ApiException catch (error) {
      // A read that lost its connection is asked once more on a new one. A change isn't: the server may
      // have made it before the connection dropped.
      if (method != 'GET' || (error.cause is! HttpException && error.cause is! SocketException)) {
        rethrow;
      }
      return _attempt(method, path, body: body, file: file, headers: headers, query: query, limit: limit);
    }
  }

  Future<(int, HttpHeaders, Uint8List)> _attempt(
    String method,
    String path, {
    Object? body,
    List<int>? file,
    Map<String, String> headers = const {},
    Map<String, String>? query,
    required int limit,
  }) async {
    final base = Uri.parse('$server$path');
    final uri = query == null ? base : base.replace(queryParameters: query);
    _certificateProblem = null;
    try {
      final request = await _http.openUrl(method, uri).timeout(timeout);
      // A redirect must never carry the password or the session to another address.
      request.followRedirects = false;
      request.headers
        ..set(contractHeader, '$clientContract')
        ..set(HttpHeaders.acceptHeader, 'application/json');
      headers.forEach(request.headers.set);
      if (_token != null) {
        request.headers.set(HttpHeaders.authorizationHeader, 'Bearer $_token');
      }
      if (body != null) {
        final bytes = utf8.encode(jsonEncode(body));
        request.headers.contentType = ContentType.json;
        request.contentLength = bytes.length;
        request.add(bytes);
      } else if (file != null) {
        request.headers.contentType = ContentType.binary;
        request.contentLength = file.length;
        request.add(file);
      }
      final response = await request.close().timeout(timeout);
      final received = BytesBuilder(copy: false);
      await for (final chunk in response.timeout(timeout)) {
        received.add(chunk);
        if (received.length > limit) {
          throw const ApiException('The server sent more than this app accepts.');
        }
      }
      return (response.statusCode, response.headers, received.takeBytes());
    } on HandshakeException catch (error) {
      final problem = _certificateProblem;
      throw ApiException(certificateMessage(problem, server), cause: problem ?? error);
    } on SocketException catch (error) {
      throw ApiException("Can't reach the server at $server.", cause: error);
    } on TimeoutException catch (error) {
      throw ApiException('The server at $server did not answer in time.', cause: error);
    } on HttpException catch (error) {
      throw ApiException("Can't reach the server at $server.", cause: error);
    }
  }

  Future<Object?> get(String path, {Map<String, String>? query}) => request('GET', path, query: query);

  Future<Object?> post(String path, [Object? body]) => request('POST', path, body: body ?? const {});

  /// The shop server's public certificate authority (PEM); works before sign-in.
  Future<String> certificateAuthority() async {
    final data = await get('/v1/connection/certificate-authority');
    final authority = data is Map ? data['certificate_authority'] : null;
    if (authority is! String || authority.isEmpty) {
      throw const ApiException('The server returned an invalid certificate authority.');
    }
    return authority;
  }

  Future<Account> signIn(String username, String password) async {
    final data = await post('/v1/auth/login', {'username': username, 'password': password, 'device': deviceName()});
    final token = data is Map ? data['access_token'] : null;
    if (token is! String || token.isEmpty) {
      throw const ApiException('The server returned an invalid sign-in response.');
    }
    _token = token;
    try {
      return await currentUser();
    } on ApiException {
      _token = null;
      rethrow;
    }
  }

  Future<Account> currentUser() async => Account.fromJson(await get('/v1/auth/me'));

  Future<void> signOut() async {
    if (_token == null) {
      return;
    }
    try {
      await post('/v1/auth/logout');
    } finally {
      _token = null;
    }
  }

  void close() => _http.close(force: true);

  ApiException _refusal(int status, String text) {
    Object? detail;
    try {
      final data = jsonDecode(text);
      detail = data is Map ? data['detail'] : null;
    } on FormatException {
      detail = null;
    }
    if (status == 404 && detail == 'Not Found') {
      // FastAPI's answer for a route this server doesn't have.
      return ApiException(
        "This server doesn't offer this yet. Ask your administrator to update Open ERP on the server.",
        status: status,
        kind: 'unsupported',
      );
    }
    if (detail is String && detail.isNotEmpty) {
      return ApiException(detail, status: status, detail: detail);
    }
    if (detail is Map && detail['message'] is String) {
      return ApiException(
        detail['message'] as String,
        status: status,
        kind: detail['error'] is String ? detail['error'] as String : null,
        detail: detail,
      );
    }
    final message = switch (status) {
      401 => 'Your sign-in has ended. Sign in again.',
      403 => "Your role doesn't allow this on the server.",
      _ => 'The server refused the request ($status).',
    };
    return ApiException(message, status: status, detail: detail);
  }
}

/// What a refused server certificate means for the person holding the phone.
String certificateMessage(CertificateProblem? problem, String server) => switch (problem) {
      CertificateProblem.wrongAddress => "The server's certificate isn't made for the address $server. Use the code your "
          'administrator gave you, or ask them to make a certificate for this address.',
      CertificateProblem.outOfDate => "The server's certificate isn't valid today. Check this phone's date; if it is right, "
          'ask your administrator to renew the server certificate.',
      _ => mismatch,
    };

/// How this phone appears in the administrators' Connected Devices list.
String deviceName() => Platform.isIOS ? 'iPhone (Open ERP app)' : 'Android phone (Open ERP app)';

/// Download the server's certificate authority and prove it is the one in the code.
///
/// Returns the certificate to save for the server. Nothing secret is sent. The first download can't
/// be checked yet, so its fingerprint must match the code; then a normal checked connection must show
/// that the server's own certificate comes from it. Someone who copied the public authority onto
/// another computer fails that second check.
Future<String> fetchAuthority(ConnectionCode code, {Duration timeout = const Duration(seconds: 10)}) async {
  final unchecked = ApiClient._unchecked(code.server, timeout: timeout);
  final String downloaded;
  try {
    downloaded = await unchecked.certificateAuthority();
  } on ApiException catch (error) {
    throw _failure(error, code.server);
  } finally {
    unchecked.close();
  }
  final String authority;
  try {
    final der = certificateDer(downloaded);
    if (certificateFingerprint(der) != code.authoritySha256) {
      throw const ConnectionCheckFailed('certificate', mismatch);
    }
    authority = certificatePem(der);
  } on FormatException {
    throw const ConnectionCheckFailed('certificate', 'The server sent a damaged certificate. $mismatch');
  }
  final checked = ApiClient(code.server, authority, timeout: timeout);
  try {
    await checked.certificateAuthority();
  } on ApiException catch (error) {
    throw _failure(error, code.server);
  } finally {
    checked.close();
  }
  return authority;
}

ConnectionCheckFailed _failure(ApiException error, String server) {
  final cause = error.cause;
  if (cause is CertificateProblem || cause is HandshakeException) {
    return ConnectionCheckFailed('certificate', error.message);
  }
  final status = error.status;
  if (status == null) {
    return ConnectionCheckFailed(
      'reach',
      "Can't reach the server at $server. Outside the shop, check that Tailscale is running and signed in on "
          "this phone; in the shop, check that the phone is on the shop's Wi-Fi.",
    );
  }
  // An older server asks for sign-in first (401) or doesn't know the request (404).
  if (status == 401 || status == 404) {
    return ConnectionCheckFailed(
      'reach',
      "The server at $server can't hand out its certificate yet. Ask your administrator to update Open ERP on "
          'the server.',
      status: status,
    );
  }
  if (status == 400) {
    return ConnectionCheckFailed(
      'reach',
      "The server doesn't answer to the address $server. Check the connection code with your administrator.",
      status: status,
    );
  }
  if (status == 426) {
    return ConnectionCheckFailed('reach', error.message, status: status);
  }
  if (status == 503) {
    return ConnectionCheckFailed(
      'reach',
      "The server at $server isn't set up to hand out its certificate. Ask your administrator to check the server.",
      status: status,
    );
  }
  return ConnectionCheckFailed(
    'reach',
    'The server at $server gave an unexpected answer ($status). Check the connection code with your administrator.',
    status: status,
  );
}
