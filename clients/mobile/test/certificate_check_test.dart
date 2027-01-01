import 'dart:typed_data';

import 'package:flutter_test/flutter_test.dart';
import 'package:open_erp_mobile/src/api/api_client.dart';
import 'package:open_erp_mobile/src/api/certificate_check.dart';
import 'package:open_erp_mobile/src/api/certificates.dart';
import 'package:open_erp_mobile/src/api/connection_code.dart';

import 'support/certificates.dart';
import 'support/fake_server.dart';

void main() {
  final tls = makeShopCertificates();
  TestCertificates certs() => tls!;

  group('a shop authority limited to private addresses', skip: tls == null ? 'needs openssl' : null, () {
    late PinnedAuthority shop;
    final now = DateTime.now();
    Uint8List server(String name) => certificateDer(certs().read('$name.pem'));

    setUpAll(() => shop = PinnedAuthority.tryParse(certs().read('shop-ca.crt'))!);

    test('vouches for its own server certificate at its own address, today', () {
      expect(shop.check(server('shop-server'), '127.0.0.1', now), isNull);
      expect(shop.check(server('shop-server'), '127.0.0.5', now), CertificateProblem.wrongAddress);
      expect(shop.check(server('shop-wrong-address'), '127.0.0.1', now), CertificateProblem.wrongAddress);
      expect(shop.check(server('shop-server'), '127.0.0.1', now.add(const Duration(days: 60))), CertificateProblem.outOfDate);
    });

    test('refuses an altered certificate, an impostor, and anything it cannot read', () {
      final altered = Uint8List.fromList(server('shop-server'));
      altered[altered.length ~/ 3] ^= 0x01;
      expect(shop.check(altered, '127.0.0.1', now), CertificateProblem.untrusted);
      expect(shop.check(server('rogue-server'), '127.0.0.1', now), CertificateProblem.untrusted);
      expect(shop.check(server('shop-as-authority'), '127.0.0.1', now), CertificateProblem.untrusted);
      expect(shop.check(server('shop-unknown-critical'), '127.0.0.1', now), CertificateProblem.untrusted);
      expect(shop.check(Uint8List.fromList([0x30, 0x03, 0x02, 0x01, 0x00]), '127.0.0.1', now), CertificateProblem.untrusted);
      expect(PinnedAuthority.tryParse(certs().read('shop-server.pem')), isNull, reason: 'A server certificate is no authority.');
    });

    test('refuses an address outside the authority\'s own limits', () {
      final narrow = PinnedAuthority.tryParse(certs().read('narrow-ca.crt'))!;
      expect(narrow.check(server('narrow-server'), '127.0.0.1', now), CertificateProblem.untrusted);
    });

    group('over HTTPS', () {
      final servers = <FakeServer>[];

      Future<String> serve(String certificate) async {
        final server = await FakeServer.start(certs().serverContext(certificate), (request, body) =>
            (200, {'certificate_authority': certs().read('shop-ca.crt')}, const {}));
        servers.add(server);
        return server.url;
      }

      tearDown(() async {
        for (final server in servers) {
          await server.close();
        }
        servers.clear();
      });

      String fingerprint() => certificateFingerprint(certificateDer(certs().read('shop-ca.crt')));

      test("connects where Flutter's own check refuses the authority's limits", () async {
        final url = await serve('shop-server');
        final authority = await fetchAuthority(ConnectionCode(url, fingerprint()));
        final client = ApiClient(url, authority);
        expect(await client.certificateAuthority(), certs().read('shop-ca.crt'));
        client.close();
      });

      test('says which check failed', () async {
        for (final (certificate, message) in [
          ('shop-wrong-address', contains("isn't made for the address")),
          ('rogue-server', equals(mismatch)),
          ('narrow-server', equals(mismatch)),
        ]) {
          final url = await serve(certificate);
          await expectLater(
            fetchAuthority(ConnectionCode(url, fingerprint())),
            throwsA(isA<ConnectionCheckFailed>()
                .having((error) => error.step, 'step', 'certificate')
                .having((error) => error.message, 'message', message)),
            reason: certificate,
          );
        }
        final url = await serve('shop-server');
        final later = ApiClient(url, certs().read('shop-ca.crt'), now: () => DateTime.now().add(const Duration(days: 60)));
        await expectLater(later.certificateAuthority(),
            throwsA(isA<ApiException>().having((error) => error.message, 'message', contains("isn't valid today"))));
        later.close();
      });
    });
  });
}
