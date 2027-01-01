import 'package:flutter_test/flutter_test.dart';
import 'package:open_erp_mobile/src/api/api_client.dart';
import 'package:open_erp_mobile/src/api/saw_api.dart';

import 'support/certificates.dart';
import 'support/fake_server.dart';

const travelerScan = 'OPEN-ERP:TRAVELER:5b0e8f6e-2d1c-4d0a-9a51-0e5c2b8d4a17';
const tagScan = 'OPEN-ERP:CERT:cert-1';

void main() {
  final certificates = makeCertificates();

  group('the saw calls the existing server routes', skip: certificates == null ? 'needs openssl' : null, () {
    late FakeServer server;
    late ApiClient client;
    var inspected = true;

    setUp(() async {
      inspected = true;
      server = await FakeServer.start(certificates!.serverContext('shop-server'), (request, body) => switch (request.uri.path) {
            '/v1/job-certificates/lookup-traveler' => (
                200,
                {
                  'traveler_id': 't-1', 'job_id': 'job/1', 'record_id': 'line-1', 'part_number': 'SAW-1', 'revision': 'A',
                  'quantity': 50, 'due_date': '2027-02-01', 'customer': 'Synthetic', 'po_number': 'SAW-PO',
                  'is_component': false, 'certificate_link': null,
                },
                const {},
              ),
            '/v1/jobs/job%2F1' || '/v1/jobs/job/1' => (200, {'entity_id': 'job/1', 'part_build_id': 'build-1'}, const {}),
            '/v1/inspection-jobs/linked-counts' => (
                200,
                inspected
                    ? {'path': 'P/job.xlsx', 'line_id': 'line-1', 'sha256': 'old', 'counts': {'parts_cut': 20, 'finished_pieces': 3}}
                    : null,
                const {},
              ),
            '/v1/job-certificates/lookup-certificate' => (
                200,
                {'certificate_id': 'cert-1', 'cert_number': 'C-100', 'heat_number': 'H-7', 'certificate_version': 'v1'},
                const {},
              ),
            '/v1/job-certificates' => (
                201,
                {'created': true, 'certificate_link': {'certificate_id': 'cert-1', 'cert_number': 'C-100', 'attached_by_name': 'saw'}},
                const {},
              ),
            '/v1/inspection-jobs/counts' => (200, {'path': 'P/job.xlsx', 'sha256': 'new'}, const {}),
            _ => (404, {'detail': 'Not Found'}, const {}),
          });
      client = ApiClient(server.url, certificates.shopAuthority);
    });

    tearDown(() async {
      client.close();
      await server.close();
    });

    test('link a tag and add parts cut, sending only scans, versions and counts', () async {
      final saw = SawApi(client);
      final traveler = await saw.lookupTraveler(travelerScan);
      final counts = (await saw.counts(traveler))!;
      expect((counts.partsCut, counts.finishedPieces), (20, 3));
      final material = await saw.lookupMaterial(tagScan);
      expect((await saw.attach(traveler, material)).certNumber, 'C-100');
      final saved = await saw.saveCounts(traveler, counts, 25);
      expect((saved.sha256, saved.partsCut), ('new', 25));

      expect(server.bodyOf('/v1/inspection-jobs/linked-counts'), {
        'part_build_id': 'build-1', 'part_number': 'SAW-1', 'revision': 'A', 'po_number': 'SAW-PO',
        'line_id': 'line-1', 'customer': 'Synthetic',
      });
      expect(server.bodyOf('/v1/job-certificates'),
          {'traveler_scan': travelerScan, 'certificate_scan': tagScan, 'certificate_version': 'v1'});
      // Finished pieces go back unchanged, and the save names the version read so it can't overwrite a newer count.
      expect(server.bodyOf('/v1/inspection-jobs/counts'), {
        'path': 'P/job.xlsx', 'counts': {'parts_cut': 25, 'finished_pieces': 3}, 'expected_sha256': 'old', 'line_id': 'line-1',
      });
    });

    test('a job without an inspection has no counts', () async {
      inspected = false;
      final saw = SawApi(client);
      expect(await saw.counts(await saw.lookupTraveler(travelerScan)), isNull);
    });

    test('a server without a route says to update the server', () async {
      await expectLater(client.get('/v1/not-here'), throwsA(isA<ApiException>()
          .having((error) => error.kind, 'kind', 'unsupported')
          .having((error) => error.message, 'message', contains('update Open ERP on the server'))));
    });
  });
}
