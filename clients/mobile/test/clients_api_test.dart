import 'dart:convert';

import 'package:crypto/crypto.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:open_erp_mobile/src/api/api_client.dart';
import 'package:open_erp_mobile/src/api/clients_api.dart';

import 'support/certificates.dart';
import 'support/fake_server.dart';

const acme = ClientSummary(id: 'c-1', name: 'Acme Tool', code: 'ACME', city: 'Dayton');
const folder = '100 CUSTOMERS/ACME - Acme Tool';

void main() {
  test('a note file is named by time and author and reads in Notepad', () {
    expect(noteName(DateTime(2027, 1, 1, 9, 5), 'Sam O\'Saw / Office'), '2027-01-01 0905 Sam OSaw Office.txt');
    expect(noteBytes('line one\nline two'), utf8.encode('line one\r\nline two'));
    expect(noteText([0xEF, 0xBB, 0xBF, ...utf8.encode('a\r\nb')]), 'a\nb');
  });

  final certificates = makeCertificates();
  group('contacts and notes call the existing server routes', skip: certificates == null ? 'needs openssl' : null, () {
    late FakeServer server;
    late ApiClient client;
    var hasFolder = true;
    var hasNotes = true;

    setUp(() async {
      hasFolder = true;
      hasNotes = true;
      server = await FakeServer.start(certificates!.serverContext('shop-server'), (request, body) {
        final path = request.uri.queryParameters['path'] ?? '';
        return switch ((request.method, request.uri.path)) {
          ('POST', '/v1/customers') => (201, {...(body as Map), 'entity_id': 'c-2', 'updated_at': 'now'}, const {}),
          ('GET', '/v1/files/record-folder') => (200, {'path': hasFolder ? folder : null, 'created': false}, const {}),
          ('POST', '/v1/files/record-folder') => (201, {'path': folder, 'created': true}, const {}),
          ('GET', '/v1/files/list') => hasNotes
              ? (200, {'path': path, 'entries': [
                  {'name': '2026-12-01 1000 Sam.txt', 'kind': 'file', 'size': 3, 'modified': ''},
                  {'name': 'photo.jpg', 'kind': 'file', 'size': 3, 'modified': ''},
                  {'name': '2027-01-01 0930 Sam.txt', 'kind': 'file', 'size': 3, 'modified': ''},
                ]}, const {})
              : (404, {'detail': {'error': 'not_found', 'message': 'Not found.'}}, const {}),
          ('POST', '/v1/files/content') => (201, {'path': path, 'sha256': 'a' * 64, 'size': 3, 'created': true}, const {}),
          ('PUT', '/v1/files/content') => request.headers.value('if-match') == '"${'a' * 64}"'
              ? (200, {'path': path, 'sha256': 'b' * 64}, const {})
              : (412, {'detail': {'error': 'changed', 'message': 'The file changed.'}}, const {}),
          _ => (404, {'detail': 'Not Found'}, const {}),
        };
      });
      client = ApiClient(server.url, certificates.shopAuthority);
    });

    tearDown(() async {
      client.close();
      await server.close();
    });

    test('a new contact sends the company and the person as a new record', () async {
      final saved = await ClientsApi(client).createContact(const NewContact(
        name: ' Acme Tool ', code: 'ACME', phone: '555-0100', personName: 'Pat Buyer', personEmail: 'pat@acme.test',
      ));
      expect((saved.id, saved.name, saved.code), ('c-2', 'Acme Tool', 'ACME'));
      final body = server.bodyOf('/v1/customers') as Map;
      expect((body['name'], body['is_customer'], body['is_supplier']), ('Acme Tool', true, false));
      expect(body['contacts'], [
        {'entity_id': 'new', 'name': 'Pat Buyer', 'title': '', 'phone': '', 'email': 'pat@acme.test', 'is_primary': true},
      ]);
    });

    test("a client's notes list newest first, and none before the folder or NOTES exists", () async {
      expect((await ClientsApi(client).notes(acme)).map((note) => note.title), ['2027-01-01 0930 Sam', '2026-12-01 1000 Sam']);
      hasNotes = false;
      expect(await ClientsApi(client).notes(acme), isEmpty);
      hasFolder = false;
      expect(await ClientsApi(client).notes(acme), isEmpty);
    });

    test('a note is added in the client NOTES folder, then replaced only from the version saved', () async {
      final clients = ClientsApi(client);
      final saved = await clients.addNote(acme, 'Sam', DateTime(2027, 1, 1, 9, 30), 'Wants 50 pcs\nby March');
      expect(saved.path, '$folder/NOTES/2027-01-01 0930 Sam.txt');
      final upload = server.requests.firstWhere((request) => request.$1 == 'POST' && request.$2 == '/v1/files/content');
      expect(upload.$4, 'Wants 50 pcs\r\nby March');
      expect(upload.$3.value('x-content-sha256'), sha256.convert(noteBytes('Wants 50 pcs\nby March')).toString());
      expect((await clients.replaceNote(saved, 'Wants 60 pcs')).version, 'b' * 64);
      await expectLater(clients.replaceNote(SavedNote(saved.path, 'c' * 64), 'Old copy'),
          throwsA(isA<ApiException>().having((error) => error.status, 'status', 412)));
    });
  });
}
