import 'dart:convert';

import 'package:crypto/crypto.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:open_erp_mobile/src/api/api_client.dart';
import 'package:open_erp_mobile/src/api/board_api.dart';

import 'support/certificates.dart';
import 'support/fake_server.dart';

Map<String, Object?> step(int number, String station, {bool completed = false, num? minutes = 2}) => {
      'station': station, 'op_type': 'Op $number', 'description': '', 'minutes_each': minutes,
      'completed': completed, 'operation_number': number, 'machine_id': '',
    };

BoardCard card({String location = 'New', List<Map<String, Object?>>? steps, String warning = '', Map<String, Object?> row = const {}}) =>
    BoardCard({
      'row': {'line_id': 'line-1', 'po_number': '78051', 'order_type': 'Standard', 'release_number': 0, ...row},
      'location': location, 'version': 3, 'source': 'traveler', 'warning': warning, 'reviewed': true,
      'steps': steps ?? [step(10, 'Saw'), step(20, 'Mill')],
    });

void main() {
  // The same cases as packages/po-builder/tests/test_po_model.py, so the server recognizes the card.
  for (final (typed, release, expected) in [
    ('78051', 4, '78051-R04'),
    ('78051-R04', 4, '78051-R04'),
    ('78051-r4', 4, '78051-R04'),
    ('78051 - R04 ', 4, '78051-R04'),
    ('78051-R03', 4, '78051-R03-R04'),
    ('78051-R11', 1, '78051-R11-R01'),
    ('78051', 12, '78051-R12'),
  ]) {
    test('release $release of "$typed" reads $expected, as on the desktop', () {
      expect(releaseReference(typed, release), expected);
      expect(orderDisplayNumber(typed, 'Release', release), expected);
    });
  }

  test("a card's PO number reads as the desktop shows it", () {
    expect(card().displayNumber, '78051');
    expect(card(row: {'order_type': 'Blanket'}).displayNumber, '78051 - Blanket');
    expect(card(row: {'order_type': 'Release', 'blanket_po_number': 'B-9', 'release_number': 2}).displayNumber, 'B-9-R02');
  });

  test('Start / Finish moves along the route in the desktop\'s words', () {
    expect(card().nextMove?.label, 'Start Op 10 at Saw');
    expect(card(location: 'Saw').nextMove?.label, 'Finish Op 10 and move to Mill');
    expect(card(location: 'Mill', steps: [step(10, 'Saw', completed: true), step(20, 'Mill')]).nextMove?.done,
        'Finished Op 20 and moved to Complete');
  });

  test("a card the server wouldn't move says why instead", () {
    final finished = card(location: 'Complete', steps: [step(10, 'Saw', completed: true)]);
    expect((finished.nextMove, finished.blocked), (null, 'Every operation is finished.'));
    final warned = card(warning: 'The traveler changed; review the route.');
    expect((warned.nextMove, warned.blocked), (null, 'The traveler changed; review the route.'));
    final untimed = card(steps: [step(10, 'Saw', minutes: null)]);
    expect((untimed.nextMove, untimed.blocked), (null, "Review this card's route on the desktop first."));
    final closed = card(row: {'closed': true});
    expect(closed.dropChoices('Saw').$2, 'This PO line is closed, so its card cannot move.');
  });

  test('work centers have the same colors as on Windows', () {
    // From master_schedule.board_model.work_center_color, including two custom work centers.
    expect([for (final name in ['Saw', 'Grinder', 'EDM']) workCenterColor(name)], [0xFF246B45, 0xFF7D4A36, 0xFF8A365B]);
    expect(card(location: 'Saw').color, workCenterColor('Mill'), reason: 'Colored by where it goes next.');
  });

  test('dropping on a column offers what the Windows board offers', () {
    List<String> labels(BoardCard card, String stage) => [for (final move in card.dropChoices(stage).$1) move.label];
    final atNew = card(steps: [step(10, 'Saw'), step(20, 'Mill'), step(30, 'Inspection')]);
    expect(labels(atNew, 'Saw'), ['Start Op 10 at Saw']);
    expect(labels(atNew, 'Mill'), ['Move to Mill without finishing']);
    final atSaw = card(location: 'Saw', steps: [step(10, 'Saw'), step(20, 'Mill'), step(30, 'Inspection')]);
    expect(labels(atSaw, 'Mill'), ['Finish Op 10 and move to Mill']);
    expect(labels(atSaw, 'Inspection'), ['Finish Ops 10–20 and move to Inspection', 'Move to Inspection without finishing']);
    final through = atSaw.dropChoices('Inspection').$1.first;
    expect((through.through, through.finished), (1, 2));
    expect(labels(atSaw, 'Complete'), ['Finish Ops 10–30 and move to Complete']);
    expect(labels(atNew, 'Complete'), isEmpty);
    expect(atNew.dropChoices('Complete').$2, 'Finish the route before moving to Complete.');
    final done = card(location: 'Mill', steps: [step(10, 'Saw', completed: true), step(20, 'Mill')]);
    expect(done.dropChoices('New').$2, 'New means no operations are finished. Reopen the finished operations first.');
    expect(labels(atSaw, 'Saw'), isEmpty);
    expect(atSaw.dropChoices('Saw').$2, '', reason: 'Dropping where it already is does nothing.');
  });

  test('invoice columns need full invoices, when the role sees invoice figures', () {
    final complete = [step(10, 'Saw', completed: true)];
    BoardCard finished(Map<String, Object?> row) => card(location: 'Complete', steps: complete, row: {'quantity': 5, ...row});
    expect(finished({'invoiced_quantity': 3, 'invoices': [{}]}).dropChoices('Invoiced').$2,
        'Invoiced needs saved invoices covering the full ordered quantity.');
    expect(finished({'invoiced_quantity': 5, 'invoices': [{}]}).dropChoices('Invoiced').$1.single.kind, 'relocate');
    // A Shop Floor role isn't sent invoice figures; the server checks and explains instead.
    expect(finished({}).dropChoices('Invoiced').$1.single.kind, 'relocate');
    expect(finished({'invoiced_quantity': 5, 'invoices': [{}]}).state(DateTime(2027)), CardState.ready);
  });

  test("the filter finds a part, PO, customer, invoice or comment, and keeps an assembly's components", () {
    BoardCard line(String id, Map<String, Object?> row) => card(row: {'line_id': id, ...row});
    final snapshot = BoardSnapshot(const ['New'], [
      line('a', {'part_number': 'BRK-100', 'customer': 'Acme Tool', 'comment': 'rush', 'invoices': [{'invoice_number': 'INV-9'}]}),
      line('b', {'part_number': 'PIN-7', 'customer': 'Bolt Works', 'po_number': '5521', 'due_date': '2026-12-20'}),
      line('c', {'part_number': 'SUB-1', 'customer': 'Acme Tool', 'po_number': '', 'is_component_job': true, 'root_line_id': 'a'}),
    ]);
    List<String> ids(BoardFilter filter) => [for (final card in snapshot.shown(filter, DateTime(2027))) card.lineId];
    expect(ids(const BoardFilter()), ['a', 'b', 'c']);
    expect(ids(const BoardFilter(search: 'brk')), ['a', 'c'], reason: 'A component follows its assembly.');
    expect(ids(const BoardFilter(search: '5521')), ['b']);
    expect(ids(const BoardFilter(search: 'inv-9')), ['a', 'c']);
    expect(ids(const BoardFilter(search: ' RUSH ')), ['a', 'c']);
    expect(ids(const BoardFilter(customer: 'bolt works')), ['b']);
    expect(ids(const BoardFilter(search: 'brk', customer: 'Bolt Works')), isEmpty);
    expect(ids(const BoardFilter(quick: QuickFilter.late)), ['b']);
    expect(snapshot.customers, ['Acme Tool', 'Bolt Works']);
  });

  final certificates = makeCertificates();
  group('the board calls the existing server routes', skip: certificates == null ? 'needs openssl' : null, () {
    final drawing = utf8.encode('%PDF drawing');
    late FakeServer server;
    late ApiClient client;

    setUp(() async {
      final raw = card(location: 'Saw').raw;
      server = await FakeServer.start(certificates!.serverContext('shop-server'), (request, body) => switch (request.uri.path) {
            '/v1/shop-board' => (200, {'stages': ['New', 'Saw', 'Mill'], 'cards': [raw], 'machines': []}, const {}),
            '/v1/shop-board/advance' || '/v1/shop-board/relocate' => (204, null, const {}),
            '/v1/shop-board/history' => (200, ['2027-01-01T09:00  Relocate only: Saw -> Mill; operation completion unchanged'], const {}),
            '/v1/generated/shop-board/sources' => (
                200,
                {
                  'documents': [
                    for (final (path, category, include) in [
                      ('P/DRAWINGS/b.pdf', 'Manufacturing Drawings', true),
                      ('P/PO/order.pdf', 'Purchase Orders', true),
                      ('J/TRAVELERS/t.pdf', 'Travelers', true),
                      ('P/DRAWINGS/old.pdf', 'Manufacturing Drawings', false),
                    ])
                      {'path': path, 'sha256': '0' * 64, 'category': category, 'include': include, 'copies': [path]},
                  ],
                  'warnings': [],
                },
                const {},
              ),
            '/v1/files/content' => (
                200,
                drawing,
                {'X-Content-SHA256': request.uri.queryParameters['path'] == 'good.pdf' ? sha256.convert(drawing).toString() : '1' * 64},
              ),
            _ => (404, {'detail': 'Not Found'}, const {}),
          });
      client = ApiClient(server.url, certificates.shopAuthority);
    });

    tearDown(() async {
      client.close();
      await server.close();
    });

    test('load, move a card back exactly as received, and list its traveler and drawings', () async {
      final board = BoardApi(client);
      final snapshot = await board.load();
      expect(snapshot.stages, ['New', 'Saw', 'Mill']);
      final saw = snapshot.cardsAt('Saw').single;
      await board.advance(saw);
      expect(jsonEncode(server.bodyOf('/v1/shop-board/advance')), jsonEncode({'card': saw.raw}));
      expect((await board.documents(saw)).map((document) => document.path), ['J/TRAVELERS/t.pdf', 'P/DRAWINGS/b.pdf']);
      expect(server.bodyOf('/v1/generated/shop-board/sources'), saw.documentKey);
    });

    test('a move without finishing names the column, and the card history reads back', () async {
      final board = BoardApi(client);
      final saw = (await board.load()).cardsAt('Saw').single;
      await board.relocate(saw, 'Mill');
      expect(jsonEncode(server.bodyOf('/v1/shop-board/relocate')), jsonEncode({'card': saw.raw, 'station': 'Mill'}));
      expect(await board.history(saw), ['2027-01-01T09:00  Relocate only: Saw -> Mill; operation completion unchanged']);
    });

    test('a download that arrives damaged is refused', () async {
      expect(await client.download('good.pdf'), drawing);
      await expectLater(client.download('bad.pdf'),
          throwsA(isA<ApiException>().having((error) => error.message, 'message', contains('damaged'))));
    });
  });
}
