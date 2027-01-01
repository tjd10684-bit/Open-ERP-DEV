import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:open_erp_mobile/src/api/api_client.dart';
import 'package:open_erp_mobile/src/api/certificates.dart';
import 'package:open_erp_mobile/src/api/connection_code.dart';

import 'support/certificates.dart';
import 'support/fake_server.dart';

String fingerprintOf(String pem) => certificateFingerprint(certificateDer(pem));

void main() {
  final certificates = makeCertificates();
  final skip = certificates == null ? 'Making test certificates needs openssl.' : null;

  group('connection codes and sign-in over HTTPS', skip: skip, () {
    final tls = certificates!;
    final servers = <FakeServer>[];

    Future<FakeServer> serve(String certificate, Handler handler) async {
      final server = await FakeServer.start(tls.serverContext(certificate), handler);
      servers.add(server);
      return server;
    }

    Handler handingOut(String authority) => (request, body) => request.uri.path == '/v1/connection/certificate-authority'
        ? (200, {'certificate_authority': authority}, const {})
        : (404, {'detail': 'Not Found'}, const {});

    tearDown(() async {
      for (final server in servers) {
        await server.close();
      }
      servers.clear();
    });

    test('a phone trusts the server through its code alone', () async {
      // A key saved in the same file by mistake must not be kept.
      final mixed = '-----BEGIN PRIVATE KEY-----\nc2VjcmV0\n-----END PRIVATE KEY-----\n${tls.shopAuthority}';
      final server = await serve('shop-server', handingOut(mixed));
      final authority = await fetchAuthority(ConnectionCode(server.url, fingerprintOf(tls.shopAuthority)));
      expect(authority, certificatePem(certificateDer(tls.shopAuthority)));
      expect(authority, isNot(contains('PRIVATE KEY')));
      expect(await ApiClient(server.url, authority).certificateAuthority(), mixed);
      // The phone's own trusted certificates never stand in for the shop's.
      await expectLater(ApiClient(server.url, tls.otherAuthority).certificateAuthority(),
          throwsA(isA<ApiException>().having((error) => error.message, 'message', mismatch)));
    });

    test("a code for another authority is refused before anything is saved", () async {
      final server = await serve('shop-server', handingOut(tls.shopAuthority));
      await expectLater(
        fetchAuthority(ConnectionCode(server.url, fingerprintOf(tls.otherAuthority))),
        throwsA(isA<ConnectionCheckFailed>()
            .having((error) => error.step, 'step', 'certificate')
            .having((error) => error.message, 'message', mismatch)),
      );
    });

    test('a copied authority does not make an impostor trusted', () async {
      // The authority is public, so an impostor can hand it out too, but can't show a certificate from it.
      final impostor = await serve('other-server', handingOut(tls.shopAuthority));
      await expectLater(
        fetchAuthority(ConnectionCode(impostor.url, fingerprintOf(tls.shopAuthority))),
        throwsA(isA<ConnectionCheckFailed>().having((error) => error.step, 'step', 'certificate')),
      );
    });

    test('a certificate made for another address is refused', () async {
      final server = await serve('wrong-address', handingOut(tls.shopAuthority));
      await expectLater(
        fetchAuthority(ConnectionCode(server.url, fingerprintOf(tls.shopAuthority))),
        throwsA(isA<ConnectionCheckFailed>()
            .having((error) => error.step, 'step', 'certificate')
            .having((error) => error.message, 'message', contains("isn't made for the address"))),
      );
    });

    test('an unreachable server says to check Tailscale or the Wi-Fi', () async {
      final socket = await ServerSocket.bind(InternetAddress.loopbackIPv4, 0);
      final port = socket.port;
      await socket.close();
      await expectLater(
        fetchAuthority(ConnectionCode('https://127.0.0.1:$port', fingerprintOf(tls.shopAuthority)),
            timeout: const Duration(seconds: 3)),
        throwsA(isA<ConnectionCheckFailed>()
            .having((error) => error.step, 'step', 'reach')
            .having((error) => error.message, 'message', contains('Tailscale'))),
      );
    });

    test('sign-in names the contract and the phone, then uses the session', () async {
      final server = await serve('shop-server', (request, body) => switch (request.uri.path) {
            '/v1/auth/login' => (200, {'access_token': 'session-token', 'token_type': 'bearer'}, const {}),
            '/v1/auth/me' => (
                200,
                {
                  'id': 'account-1', 'username': 'saw', 'employee_name': 'Sam Saw', 'is_admin': false,
                  'roles': [{'role_id': 'shop', 'name': 'Shop Floor'}],
                  'modules': ['master_schedule', 'job_traveler'], 'permissions': ['make_changes'],
                },
                const {},
              ),
            '/v1/auth/logout' => (204, null, const {}),
            _ => (404, {'detail': 'Not Found'}, const {}),
          });
      final client = ApiClient(server.url, tls.shopAuthority);
      final account = await client.signIn('saw', 'correct horse');
      expect(account.displayName, 'Sam Saw');
      expect(account.roles, ['Shop Floor']);
      expect(account.opensAny(['master_schedule']), isTrue);
      expect(account.opensAny(['customer_registry', 'quote_builder']), isFalse);
      await client.signOut();
      expect(client.signedIn, isFalse);
      client.close();

      expect([for (final (method, path, _, _) in server.requests) '$method $path'],
          ['POST /v1/auth/login', 'GET /v1/auth/me', 'POST /v1/auth/logout']);
      expect(server.requests.map((request) => request.$3.value(contractHeader)), everyElement('$clientContract'));
      final (_, _, loginHeaders, loginBody) = server.requests.first;
      expect(loginHeaders.value(HttpHeaders.authorizationHeader), isNull);
      expect(loginBody, {'username': 'saw', 'password': 'correct horse', 'device': deviceName()});
      expect(server.requests[1].$3.value(HttpHeaders.authorizationHeader), 'Bearer session-token');
    });

    test('a redirect is never followed, so a password never goes elsewhere', () async {
      final server = await serve('shop-server', (request, body) => request.uri.path == '/v1/auth/login'
          ? (307, null, {'location': '/v1/elsewhere'})
          : (200, {'detail': 'followed'}, const {}));
      final client = ApiClient(server.url, tls.shopAuthority);
      await expectLater(client.signIn('saw', 'secret'),
          throwsA(isA<ApiException>().having((error) => error.status, 'status', 307)));
      client.close();
      expect(server.requests.map((request) => request.$2), ['/v1/auth/login']);
    });

    test("refusals carry the server's message and error name", () async {
      final server = await serve('shop-server', (request, body) => switch (body) {
            {'username': 'newer'} => (
                426,
                {'detail': {'error': 'server-too-old', 'message': 'This app is newer than this Open ERP server.'}},
                const {},
              ),
            _ => (401, {'detail': 'Invalid username or password.'}, const {}),
          });
      final client = ApiClient(server.url, tls.shopAuthority);
      await expectLater(client.signIn('newer', 'secret'), throwsA(isA<ApiException>()
          .having((error) => error.kind, 'kind', 'server-too-old')
          .having((error) => error.message, 'message', 'This app is newer than this Open ERP server.')));
      await expectLater(client.signIn('saw', 'wrong'), throwsA(isA<ApiException>()
          .having((error) => error.status, 'status', 401)
          .having((error) => error.message, 'message', 'Invalid username or password.')));
      expect(client.signedIn, isFalse);
      client.close();
    });

    test('a read that loses its connection is asked once more; a change is never sent twice', () async {
      // Like a connection the server closed while it sat idle: the first one is dropped unanswered.
      final socket = await SecureServerSocket.bind(InternetAddress.loopbackIPv4, 0, tls.serverContext('shop-server'));
      var connections = 0;
      socket.listen((connection) {
        final first = ++connections == 1;
        final received = StringBuffer();
        connection.listen((data) {
          received.write(String.fromCharCodes(data));
          if (!received.toString().contains('\r\n\r\n')) {
            return;
          }
          if (first) {
            connection.destroy();
          } else {
            connection
              ..write('HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 11\r\n'
                  'Connection: close\r\n\r\n{"ok":true}')
              ..close();
          }
        });
      });
      final client = ApiClient('https://127.0.0.1:${socket.port}', tls.shopAuthority);
      expect(await client.get('/v1/compatibility'), {'ok': true});
      expect(connections, 2);

      connections = 0;
      await expectLater(client.post('/v1/shop-board/advance', {'card': {}}),
          throwsA(isA<ApiException>().having((error) => error.status, 'status', isNull)));
      expect(connections, 1);
      client.close();
      await socket.close();
    });  });
}
