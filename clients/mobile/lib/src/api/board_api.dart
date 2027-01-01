/// The Shop Board through the existing server routes: the board, one card move, and a card's PDFs.
///
/// The server checks every move with the desktop's rules and the card's version, so a card is sent back
/// exactly as it was received.
library;

import 'dart:convert';
import 'dart:typed_data';

import 'package:crypto/crypto.dart';

import 'api_client.dart';

const travelerCategories = {'Travelers'};
const drawingCategories = {'Manufacturing Drawings', 'Inspection Drawings'};
const finishedStages = {'Complete', 'Invoiced', 'Delivered'};
const invoiceStages = {'Invoiced', 'Delivered'};
const reviewRoute = "Review this card's route on the desktop first.";

/// How a card looks at a glance, as on the Windows board.
enum CardState { plain, late, blocked, ready }

/// One board change, as `kanban_board.Move`. Undo reopens the [finished] operations, or moves the card back.
class Move {
  const Move(this.kind, this.station, this.label, this.done, {this.through, this.finished = 0});

  /// `advance`, `relocate` or `reopen`.
  final String kind;

  /// Where the card ends up.
  final String station;
  final String label;
  final String done;
  final int? through;
  final int finished;
}

/// `board_model.work_center_color`: the same color for a work center on every client.
int workCenterColor(String station) {
  const colors = {
    'New': 0xFF526170, 'Material': 0xFF76551B, 'Saw': 0xFF246B45, 'Lathe': 0xFF235FA0, 'Mill': 0xFF7546A0,
    'Outsource': 0xFF9A451C, 'Inspection': 0xFF126B75, 'Complete': 0xFF356331, 'Invoiced': 0xFF2C4F86,
    'Delivered': 0xFF575757,
  };
  final known = colors[station];
  if (known != null) {
    return known;
  }
  const custom = [0xFF8A365B, 0xFF435B94, 0xFF626821, 0xFF7D4A36, 0xFF376D61, 0xFF64508C];
  final digest = sha256.convert(utf8.encode(station.toLowerCase())).bytes;
  return custom[(digest[0] << 8 | digest[1]) % custom.length];
}

String _text(Map data, String key) => data[key] is String ? data[key] as String : '';
int _int(Map data, String key) => data[key] is int ? data[key] as int : 0;

/// `PO-Rnn` for a numbered release, as `po_builder.po_model.release_reference` writes it.
String releaseReference(String poNumber, int releaseNumber) {
  final suffix = RegExp('\\s*-\\s*R0*$releaseNumber\\s*\$', caseSensitive: false);
  return '${poNumber.trim().replaceFirst(suffix, '')}-R${releaseNumber.toString().padLeft(2, '0')}';
}

/// The PO number as the desktop shows it, as `po_builder.po_model.order_display_number` writes it.
String orderDisplayNumber(String poNumber, String orderType, int releaseNumber) {
  if (orderType == 'Blanket') {
    return '$poNumber - Blanket';
  }
  if (orderType == 'Release') {
    return releaseNumber != 0 ? releaseReference(poNumber, releaseNumber) : '$poNumber - Release (unsaved)';
  }
  return poNumber;
}

class BoardStep {
  const BoardStep({
    required this.station,
    required this.opType,
    required this.description,
    required this.hasMinutes,
    required this.completed,
    required this.operationNumber,
  });

  factory BoardStep.fromJson(Map data) => BoardStep(
        station: _text(data, 'station'),
        opType: _text(data, 'op_type'),
        description: _text(data, 'description'),
        hasMinutes: data['minutes_each'] is num,
        completed: data['completed'] == true,
        operationNumber: _int(data, 'operation_number'),
      );

  final String station;
  final String opType;
  final String description;
  final bool hasMinutes;
  final bool completed;
  final int operationNumber;
}

class BoardCard {
  BoardCard(this.raw)
      : row = raw['row'] is Map ? raw['row'] as Map : const {},
        steps = [for (final step in (raw['steps'] is List ? raw['steps'] as List : const [])) if (step is Map) BoardStep.fromJson(step)];

  /// The card exactly as the server sent it; moves send it back so the server can check its version.
  final Map<String, Object?> raw;
  final Map row;
  final List<BoardStep> steps;

  String get location => raw['location'] is String ? raw['location'] as String : 'New';
  String get warning => raw['warning'] is String ? raw['warning'] as String : '';
  String get lineId => _text(row, 'line_id');
  String get partNumber => _text(row, 'part_number');
  String get revision => _text(row, 'revision');
  String get customer => _text(row, 'customer');
  String get dueDate => _text(row, 'due_date');
  int get quantity => _int(row, 'quantity');
  int get lineNumber => _int(row, 'line_number');
  bool get isComponentJob => row['is_component_job'] == true;
  String get assemblyPartNumber => _text(row, 'assembly_part_number');
  String get rootLineId => _text(row, 'root_line_id');
  String get comment => _text(row, 'comment');
  List<String> get invoiceNumbers => [
        for (final invoice in (row['invoices'] is List ? row['invoices'] as List : const []))
          if (invoice is Map && invoice['invoice_number'] is String) invoice['invoice_number'] as String,
      ];

  String get displayNumber {
    final orderType = _text(row, 'order_type');
    final blanket = _text(row, 'blanket_po_number');
    final number = orderType == 'Release' && blanket.isNotEmpty ? blanket : _text(row, 'po_number');
    return orderDisplayNumber(number, orderType, _int(row, 'release_number'));
  }

  int? get currentIndex {
    final index = steps.indexWhere((step) => !step.completed);
    return index < 0 ? null : index;
  }

  BoardStep? get current => currentIndex == null ? null : steps[currentIndex!];

  bool get routeReady => warning.isEmpty && steps.isNotEmpty && steps.every((step) => step.station.isNotEmpty && step.hasMinutes);
  bool get canAdvance => routeReady && current != null;
  bool get isClosed => row['closed'] == true;

  /// Where Start / Finish takes the card, as `BoardCard.next_location`.
  String get nextLocation {
    final index = currentIndex;
    if (index == null) {
      return 'Complete';
    }
    if (location != steps[index].station) {
      return steps[index].station;
    }
    return index + 1 < steps.length ? steps[index + 1].station : 'Complete';
  }

  /// Full invoice coverage, when the server sent invoice figures; null when this role doesn't see them.
  bool? get invoicesCover {
    final invoiced = row['invoiced_quantity'];
    if (invoiced is! int) {
      return null;
    }
    final invoices = row['invoices'];
    return !isComponentJob && quantity > 0 && invoices is List && invoices.isNotEmpty && invoiced >= quantity;
  }

  int? daysUntilDue(DateTime today) {
    final due = DateTime.tryParse(dueDate);
    if (due == null) {
      return null;
    }
    return DateTime.utc(due.year, due.month, due.day).difference(DateTime.utc(today.year, today.month, today.day)).inDays;
  }

  /// `kanban_board.card_state`: blocked, late, ready (complete and fully invoiced) or plain.
  CardState state(DateTime today) {
    if (!routeReady) {
      return CardState.blocked;
    }
    final days = daysUntilDue(today);
    if (days != null && days < 0 && !finishedStages.contains(location)) {
      return CardState.late;
    }
    final ready = current == null && invoicesCover == true;
    return ready ? CardState.ready : CardState.plain;
  }

  /// The color Windows paints on this card: the work center it goes to next, else where it is.
  int get color => workCenterColor(canAdvance ? nextLocation : location);

  /// Start the current operation, or finish it and every one through [through]; `kanban_board.finish_move`.
  Move? finishMove([int? through]) {
    final index = currentIndex;
    final step = current;
    if (!canAdvance || index == null || step == null) {
      return null;
    }
    if (location != step.station) {
      if (through != null && through != index) {
        return null;
      }
      return Move('advance', step.station, 'Start Op ${step.operationNumber} at ${step.station}',
          'Started Op ${step.operationNumber} at ${step.station}');
    }
    final last = through ?? index;
    if (last < index || last >= steps.length) {
      return null;
    }
    final station = last + 1 < steps.length ? steps[last + 1].station : 'Complete';
    final first = steps[index].operationNumber;
    final end = steps[last].operationNumber;
    final ops = first == end ? 'Op $first' : 'Ops $first–$end';
    return Move('advance', station, 'Finish $ops and move to $station', 'Finished $ops and moved to $station',
        through: last == index ? null : last, finished: last - index + 1);
  }

  /// What Start / Finish does; null when it can't (see [blocked]).
  Move? get nextMove => finishMove();

  /// Why no card move is allowed at all; "" when some are.
  String get moveBlock {
    if (isClosed) {
      return 'This PO line is closed, so its card cannot move.';
    }
    return routeReady ? '' : (warning.isNotEmpty ? warning : reviewRoute);
  }

  String get blocked {
    final reason = moveBlock;
    if (reason.isNotEmpty) {
      return reason;
    }
    return current == null ? 'Every operation is finished.' : '';
  }

  /// Why the server would refuse moving the card to [station] without finishing work; "" if allowed.
  String relocateBlock(String station) {
    if (station == location) {
      return 'The card is already here.';
    }
    if (isComponentJob && invoiceStages.contains(station)) {
      return 'Component jobs are not customer PO lines and cannot be marked $station.';
    }
    if (!routeReady) {
      return warning.isNotEmpty ? warning : reviewRoute;
    }
    if (finishedStages.contains(station) && current != null) {
      return 'Finish the route before moving to $station.';
    }
    if (station == 'New' && steps.any((step) => step.completed)) {
      return 'New means no operations are finished. Reopen the finished operations first.';
    }
    if (invoiceStages.contains(station) && invoicesCover == false) {
      return '$station needs saved invoices covering the full ordered quantity.';
    }
    return '';
  }

  /// What dropping the card on [station] can do, most likely first, or why it can't go there;
  /// `kanban_board.drop_choices`.
  (List<Move>, String) dropChoices(String station) {
    if (station == location) {
      return (const <Move>[], '');
    }
    final blockedHere = moveBlock;
    if (blockedHere.isNotEmpty) {
      return (const <Move>[], blockedHere);
    }
    final finish = finishMove();
    if (finish != null && finish.station == station) {
      return ([finish], '');
    }
    final moves = <Move>[];
    final index = currentIndex;
    if (finish != null && index != null && location == steps[index].station) {
      for (var last = index + 1; last < steps.length; last++) {
        final move = finishMove(last);
        if (move != null && move.station == station) {
          moves.add(move);
          break;
        }
      }
    }
    final reason = relocateBlock(station);
    if (reason.isEmpty) {
      moves.add(Move('relocate', station, 'Move to $station without finishing', 'Moved to $station; no operations finished'));
    }
    return (moves, moves.isEmpty ? reason : '');
  }

  /// `BoardDocumentKey`: which documents the card refers to. The server refuses it if the card changed.
  Map<String, Object?> get documentKey => {
        'purchase_order_id': _text(row, 'purchase_order_id'),
        'line_id': lineId,
        'customer': customer,
        'order_reference': displayNumber,
        'part_number': partNumber,
        'revision': revision,
        'part_build_id': _text(row, 'part_build_id'),
        'job_id': _text(row, 'job_id'),
        'root_line_id': _text(row, 'root_line_id'),
        'is_component_job': isComponentJob,
      };
}

class BoardSnapshot {
  const BoardSnapshot(this.stages, this.cards);

  final List<String> stages;
  final List<BoardCard> cards;

  List<BoardCard> cardsAt(String stage) => [for (final card in cards) if (card.location == stage) card];

  /// The customers on the board, for the Customer filter.
  List<String> get customers {
    final names = <String, String>{};
    for (final card in cards) {
      if (card.customer.isNotEmpty) {
        names.putIfAbsent(card.customer.toLowerCase(), () => card.customer);
      }
    }
    return names.values.toList()..sort((a, b) => a.toLowerCase().compareTo(b.toLowerCase()));
  }

  /// The cards [filter] shows. As on Windows, a component's card shows when its assembly's PO line matches
  /// the search and customer.
  List<BoardCard> shown(BoardFilter filter, DateTime today) {
    final matching = {for (final card in cards) if (filter.matchesText(card)) card.lineId};
    return [
      for (final card in cards)
        if ((matching.contains(card.lineId) || (card.isComponentJob && matching.contains(card.rootLineId))) &&
            filter.quick.matches(card, today))
          card,
    ];
  }
}

/// The Windows board's quick filters, as `kanban_board.card_matches`.
enum QuickFilter {
  all('All cards'),
  late('Late'),
  dueThisWeek('Due this week'),
  needsReview('Needs review');

  const QuickFilter(this.label);

  final String label;

  bool matches(BoardCard card, DateTime today) {
    if (this == needsReview) {
      return !card.routeReady;
    }
    if (this == all) {
      return true;
    }
    final days = card.daysUntilDue(today);
    if (days == null || finishedStages.contains(card.location)) {
      return false;
    }
    return this == late ? days < 0 : days >= 0 && days <= 7;
  }
}

/// Search (part, PO, customer, invoice or comment), one customer, and a quick filter, as on Windows.
class BoardFilter {
  const BoardFilter({this.search = '', this.customer = '', this.quick = QuickFilter.all});

  final String search;

  /// Blank for any customer.
  final String customer;
  final QuickFilter quick;

  bool get isActive => search.trim().isNotEmpty || customer.isNotEmpty || quick != QuickFilter.all;

  BoardFilter copyWith({String? search, String? customer, QuickFilter? quick}) =>
      BoardFilter(search: search ?? this.search, customer: customer ?? this.customer, quick: quick ?? this.quick);

  /// `schedule_model.filter_rows` for a card: the customer exactly, the search anywhere in its text.
  bool matchesText(BoardCard card) {
    if (customer.isNotEmpty && card.customer.toLowerCase() != customer.toLowerCase()) {
      return false;
    }
    final needle = search.trim().toLowerCase();
    if (needle.isEmpty) {
      return true;
    }
    return [
      card.partNumber, card.displayNumber, _text(card.row, 'po_number'), card.customer, card.comment,
      card.assemblyPartNumber, ...card.invoiceNumbers,
    ].any((text) => text.toLowerCase().contains(needle));
  }
}

class BoardDocument {
  const BoardDocument(this.path, this.category);

  /// The file's path inside the shop's document folder.
  final String path;
  final String category;

  String get name => path.split('/').last;
  bool get isTraveler => travelerCategories.contains(category);
  bool get isDrawing => drawingCategories.contains(category);
}

abstract interface class BoardService {
  Future<BoardSnapshot> load();

  /// Start the current operation, or finish it (and every one through [through]).
  Future<void> advance(BoardCard card, {int? through});

  /// Move the card without finishing work; the server records it in the card's history.
  Future<void> relocate(BoardCard card, String station);

  /// Reopen the card's last finished operation.
  Future<void> undo(BoardCard card);

  /// The card's recorded moves, newest first.
  Future<List<String>> history(BoardCard card);

  /// The card's travelers and drawings, travelers first.
  Future<List<BoardDocument>> documents(BoardCard card);
  Future<Uint8List> download(BoardDocument document);
}

class BoardApi implements BoardService {
  const BoardApi(this.client);

  final ApiClient client;

  @override
  Future<BoardSnapshot> load() async {
    final data = await client.get('/v1/shop-board');
    final stages = data is Map ? data['stages'] : null;
    final cards = data is Map ? data['cards'] : null;
    if (stages is! List || cards is! List) {
      throw const ApiException('The server returned an invalid Shop Board.');
    }
    return BoardSnapshot(
      stages.whereType<String>().toList(),
      [for (final card in cards) if (card is Map<String, Object?>) BoardCard(card)],
    );
  }

  @override
  Future<void> advance(BoardCard card, {int? through}) =>
      client.post('/v1/shop-board/advance', {'card': card.raw, 'through': ?through});

  @override
  Future<void> relocate(BoardCard card, String station) =>
      client.post('/v1/shop-board/relocate', {'card': card.raw, 'station': station});

  @override
  Future<void> undo(BoardCard card) => client.post('/v1/shop-board/undo', {'card': card.raw});

  @override
  Future<List<String>> history(BoardCard card) async {
    final data = await client.post('/v1/shop-board/history', {'card': card.raw});
    if (data is! List) {
      throw const ApiException('The server returned an invalid card history.');
    }
    return data.whereType<String>().toList();
  }

  @override
  Future<List<BoardDocument>> documents(BoardCard card) async {
    final data = await client.post('/v1/generated/shop-board/sources', card.documentKey);
    final documents = data is Map ? data['documents'] : null;
    if (documents is! List) {
      throw const ApiException('The server returned an invalid list of documents.');
    }
    final found = [
      for (final item in documents)
        if (item is Map && item['include'] == true && item['path'] is String && item['path'].toString().toLowerCase().endsWith('.pdf'))
          BoardDocument(item['path'] as String, _text(item, 'category')),
    ].where((document) => document.isTraveler || document.isDrawing).toList();
    found.sort((a, b) => a.isTraveler == b.isTraveler ? a.name.toLowerCase().compareTo(b.name.toLowerCase()) : (a.isTraveler ? -1 : 1));
    return found;
  }

  @override
  Future<Uint8List> download(BoardDocument document) => client.download(document.path);
}

Future<void> applyMove(BoardService board, BoardCard card, Move move) => switch (move.kind) {
      'advance' => board.advance(card, through: move.through),
      'relocate' => board.relocate(card, move.station),
      _ => board.undo(card),
    };

/// The card as the server has it now; each write bumps its version, so undo works from a fresh copy.
Future<BoardCard> freshCard(BoardService board, String lineId) async {
  for (final card in (await board.load()).cards) {
    if (card.lineId == lineId) {
      return card;
    }
  }
  throw const ApiException('This card is no longer on the board. Refresh the board and check it.');
}

/// Put a card back where [move] found it, as `kanban_board.undo_move`.
Future<void> undoMove(BoardService board, String lineId, Move move, String previous) async {
  if (move.kind == 'advance' && move.finished > 0) {
    for (var count = 0; count < move.finished; count++) {
      await board.undo(await freshCard(board, lineId));
    }
  } else if (move.kind == 'reopen') {
    await board.advance(await freshCard(board, lineId));
  } else {
    await board.relocate(await freshCard(board, lineId), previous);
  }
}
