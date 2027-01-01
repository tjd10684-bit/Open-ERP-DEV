import 'dart:convert';
import 'dart:typed_data';

import 'package:flutter/gestures.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:open_erp_mobile/src/api/api_client.dart';
import 'package:open_erp_mobile/src/api/board_api.dart';
import 'package:open_erp_mobile/src/screens/board_screen.dart';

const stages = ['New', 'Saw', 'Mill', 'Inspection', 'Complete'];

Map<String, Object?> step(int number, String station, {bool completed = false}) => {
      'station': station, 'op_type': 'Op $number', 'description': '', 'minutes_each': 2,
      'completed': completed, 'operation_number': number,
    };

BoardCard card(String part, String location, {String warning = '', String due = '2027-02-01'}) => BoardCard({
      'row': {'line_id': part, 'po_number': 'PO-7', 'order_type': 'Standard', 'part_number': part, 'revision': 'A',
        'customer': 'Synthetic', 'quantity': 5, 'line_number': 1, 'due_date': due},
      'location': location, 'version': 1, 'warning': warning, 'reviewed': true,
      'steps': [step(10, 'Saw'), step(20, 'Mill'), step(30, 'Inspection')],
    });

/// Keeps the board in memory and applies moves the way the server would for these simple routes.
class FakeBoard implements BoardService {
  FakeBoard(this.cards);

  List<BoardCard> cards;
  final calls = <String>[];
  final downloaded = <String>[];
  ApiException? moveError;

  void _place(BoardCard card, String location, {int? completeThrough, int? reopen}) {
    cards = [
      for (final item in cards)
        if (item.lineId != card.lineId)
          item
        else
          BoardCard({
            ...item.raw,
            'location': location,
            'steps': [
              for (final (index, step) in (item.raw['steps'] as List).cast<Map<String, Object?>>().indexed)
                {
                  ...step,
                  if (completeThrough != null && index <= completeThrough && index >= (item.currentIndex ?? 0)) 'completed': true,
                  if (reopen == index) 'completed': false,
                },
            ],
          }),
    ];
  }

  @override
  Future<BoardSnapshot> load() async => BoardSnapshot(stages, cards);

  @override
  Future<void> advance(BoardCard card, {int? through}) async {
    if (moveError != null) {
      throw moveError!;
    }
    calls.add('advance ${card.lineId}${through == null ? '' : ' through $through'}');
    final move = card.finishMove(through)!;
    _place(card, move.station, completeThrough: move.finished == 0 ? null : (through ?? card.currentIndex));
  }

  @override
  Future<void> relocate(BoardCard card, String station) async {
    if (moveError != null) {
      throw moveError!;
    }
    calls.add('relocate ${card.lineId} to $station');
    _place(card, station);
  }

  @override
  Future<void> undo(BoardCard card) async {
    calls.add('undo ${card.lineId}');
    final last = card.steps.lastIndexWhere((step) => step.completed);
    _place(card, card.steps[last].station, reopen: last);
  }

  @override
  Future<List<String>> history(BoardCard card) async => ['2027-01-01T09:00  Relocate only: New -> Mill; operation completion unchanged'];

  @override
  Future<List<BoardDocument>> documents(BoardCard card) async =>
      const [BoardDocument('J/TRAVELERS/t.pdf', 'Travelers'), BoardDocument('P/DRAWINGS/d.pdf', 'Manufacturing Drawings')];

  @override
  Future<Uint8List> download(BoardDocument document) async {
    downloaded.add(document.path);
    return Uint8List.fromList(utf8.encode('%PDF ${document.name}'));
  }
}

void main() {
  late List<(String, String)> opened;

  Future<void> open(WidgetTester tester, FakeBoard board) async {
    opened = [];
    tester.view
      ..physicalSize = const Size(1236, 4800)
      ..devicePixelRatio = 3;
    addTearDown(tester.view.reset);
    await tester.pumpWidget(MaterialApp(
      home: BoardScreen(
        board: board,
        onSessionEnded: () {},
        today: () => DateTime(2027, 1, 1),
        openDocument: (context, name, data) async => opened.add((name, utf8.decode(data))),
      ),
    ));
    await tester.pumpAndSettle();
  }

  Future<void> drag(WidgetTester tester, String part, String stage) async {
    final gesture = await tester.startGesture(tester.getCenter(find.text('Part $part Rev A')));
    await tester.pump(kLongPressTimeout + const Duration(milliseconds: 100));
    final target = find.descendant(of: find.byType(DropGrid), matching: find.text(stage));
    await gesture.moveTo(tester.getCenter(target));
    await tester.pump();
    await gesture.up();
    await tester.pumpAndSettle();
  }

  testWidgets('search, customer and quick filters narrow every column', (tester) async {
    final board = FakeBoard([card('P-1', 'New'), card('P-2', 'New', due: '2026-12-29'), card('P-3', 'Saw')]);
    await open(tester, board);
    await tester.enterText(find.byType(TextField), 'p-2');
    await tester.pump();
    expect(find.text('New (1)'), findsOneWidget);
    expect(find.text('Saw (0)'), findsOneWidget);
    await tester.tap(find.byTooltip('Clear search'));
    await tester.pump();
    expect(find.text('New (2)'), findsOneWidget);

    await tester.tap(find.text('All cards'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Late'));
    await tester.pumpAndSettle();
    expect(find.text('New (1)'), findsOneWidget);
    expect(find.text('Part P-2 Rev A'), findsOneWidget);
    await tester.tap(find.byTooltip('Show all cards'));
    await tester.pump();
    expect(find.text('New (2)'), findsOneWidget);

    await tester.tap(find.text('Any customer'));
    await tester.pumpAndSettle();
    await tester.tap(find.descendant(of: find.byType(BottomSheet), matching: find.text('Synthetic')));
    await tester.pumpAndSettle();
    expect(find.text('Synthetic'), findsOneWidget, reason: 'The chosen customer shows on the chip.');
    expect(find.text('New (2)'), findsOneWidget);
    expect(find.text('Saw (1)'), findsOneWidget);
  });

  testWidgets('cards carry the color of their next work center and show lateness', (tester) async {
    await open(tester, FakeBoard([card('P-1', 'New', due: '2026-12-29')]));
    expect(find.text('New (1)'), findsOneWidget);
    final header = tester.widget<Container>(find.ancestor(of: find.text('Part P-1 Rev A'), matching: find.byType(Container)).first);
    expect(header.color, Color(workCenterColor('Saw')));
    expect(find.text('→ Saw'), findsOneWidget);
    expect(find.text('Qty 5 · Due 2026-12-29 · 3 d late'), findsOneWidget);
  });

  testWidgets('drag a card to a column to move it without finishing, then undo', (tester) async {
    final board = FakeBoard([card('P-1', 'New'), card('P-2', 'New')]);
    await open(tester, board);
    await drag(tester, 'P-1', 'Mill');
    expect(board.calls, ['relocate P-1 to Mill']);
    expect(find.text('Part P-1 Rev A: Moved to Mill; no operations finished.'), findsOneWidget);
    expect(find.text('New (1)'), findsOneWidget);
    expect(find.text('Mill (1)'), findsOneWidget);

    await tester.tap(find.text('Undo'));
    await tester.pumpAndSettle();
    expect(board.calls, ['relocate P-1 to Mill', 'relocate P-1 to New']);
    expect(find.text('New (2)'), findsOneWidget);
  });

  testWidgets('a drop with two possible moves asks which; a refused drop says why', (tester) async {
    final board = FakeBoard([card('P-3', 'Saw'), card('P-4', 'New')]);
    await open(tester, board);
    await drag(tester, 'P-4', 'Complete');
    expect(find.text('Finish the route before moving to Complete.'), findsOneWidget);
    expect(board.calls, isEmpty);

    await tester.tap(find.text('Saw (1)'));
    await tester.pumpAndSettle();

    await drag(tester, 'P-3', 'Inspection');
    expect(find.text('Move to Inspection without finishing'), findsOneWidget);
    await tester.tap(find.text('Finish Ops 10–20 and move to Inspection'));
    await tester.pumpAndSettle();
    expect(board.calls, ['advance P-3 through 1']);

    await tester.tap(find.text('Undo'));
    await tester.pumpAndSettle();
    expect(board.calls, ['advance P-3 through 1', 'undo P-3', 'undo P-3'], reason: 'Undo reopens both finished operations.');
  });

  testWidgets("a card page moves a card to a chosen column and shows what was recorded", (tester) async {
    final board = FakeBoard([card('P-1', 'New')]);
    await open(tester, board);
    await tester.tap(find.text('Part P-1 Rev A'));
    await tester.pumpAndSettle();
    expect(find.text('2027-01-01 09:00  Relocate only: New -> Mill; operation completion unchanged'), findsOneWidget);
    await tester.tap(find.text('Move to Column...'));
    await tester.pumpAndSettle();
    expect(find.text('Finish the route before moving to Complete.'), findsOneWidget);
    await tester.tap(find.descendant(of: find.byType(BottomSheet), matching: find.text('Mill')));
    await tester.pumpAndSettle();
    expect(board.calls, ['relocate P-1 to Mill']);
    expect(find.text('Mill (1)'), findsOneWidget);
  });

  testWidgets("a card the server won't move says why, and a refused move shows the server's reason", (tester) async {
    final board = FakeBoard([card('P-1', 'New', warning: 'The traveler changed; review the route.'), card('P-2', 'New')]);
    await open(tester, board);
    await tester.tap(find.text('Part P-1 Rev A'));
    await tester.pumpAndSettle();
    expect(find.text('The traveler changed; review the route.'), findsWidgets);
    expect(find.byType(FilledButton), findsNothing);
    expect(tester.widget<OutlinedButton>(find.widgetWithText(OutlinedButton, 'Move to Column...')).onPressed, isNull);

    await tester.pageBack();
    await tester.pumpAndSettle();
    board.moveError = const ApiException('The card changed. Refresh the board.', status: 409, kind: 'invalid');
    await tester.tap(find.text('Part P-2 Rev A'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Start Op 10 at Saw'));
    await tester.pumpAndSettle();
    expect(find.text('The card changed. Refresh the board.'), findsOneWidget);
    expect(board.calls, isEmpty);
  });

  testWidgets("a card's traveler and drawings open inside the app", (tester) async {
    final board = FakeBoard([card('P-1', 'Saw')]);
    await open(tester, board);
    await tester.tap(find.text('Saw (1)'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Part P-1 Rev A'));
    await tester.pumpAndSettle();
    expect(find.text('Finish Op 10 and move to Mill'), findsOneWidget);
    await tester.tap(find.text('d.pdf'));
    await tester.pumpAndSettle();
    expect(board.downloaded, ['P/DRAWINGS/d.pdf']);
    expect(opened, [('d.pdf', '%PDF d.pdf')]);
  });
}
