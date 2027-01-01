import 'dart:math';

import 'package:flutter/services.dart';
import 'package:material_ui/material_ui.dart';

import '../api/api_client.dart';
import '../api/board_api.dart';
import 'pdf_screen.dart';

typedef DocumentOpener = Future<void> Function(BuildContext context, String name, Uint8List data);
typedef Clock = DateTime Function();

Future<void> openPdf(BuildContext context, String name, Uint8List data) =>
    Navigator.of(context).push(MaterialPageRoute(builder: (_) => PdfScreen(name: name, data: data)));

const warningColor = Color(0xFFD97706);
const readyColor = Color(0xFF2E7D32);
const undoTime = Duration(seconds: 20);
const dragHint = 'Long-press a card to drag it to another column.';
const filterBarHeight = 100.0;

/// The Shop Board one column at a time: swipe or tap a column, tap a card, or long-press and drag it.
class BoardScreen extends StatefulWidget {
  const BoardScreen({
    super.key,
    required this.board,
    required this.onSessionEnded,
    this.openDocument = openPdf,
    this.today = DateTime.now,
  });

  final BoardService board;
  final VoidCallback onSessionEnded;
  final DocumentOpener openDocument;
  final Clock today;

  @override
  State<BoardScreen> createState() => _BoardScreenState();
}

class _BoardScreenState extends State<BoardScreen> {
  BoardSnapshot? _snapshot;
  String _error = '';
  BoardCard? _dragging;
  bool _busy = false;
  BoardFilter _filter = const BoardFilter();
  final _search = TextEditingController();

  @override
  void initState() {
    super.initState();
    _reload();
  }

  @override
  void dispose() {
    _search.dispose();
    super.dispose();
  }

  Future<void> _reload() async {
    try {
      final snapshot = await widget.board.load();
      if (mounted) {
        setState(() {
          _snapshot = snapshot;
          _error = '';
        });
      }
    } on ApiException catch (error) {
      if (error.status == 401) {
        widget.onSessionEnded();
      } else if (mounted) {
        setState(() => _error = error.message);
      }
    }
  }

  void _notify(String message, {bool error = false, SnackBarAction? action}) {
    final messenger = ScaffoldMessenger.of(context)..hideCurrentSnackBar();
    messenger.showSnackBar(SnackBar(
      content: Text(message),
      backgroundColor: error ? Theme.of(context).colorScheme.error : null,
      duration: action == null ? const Duration(seconds: 6) : undoTime,
      action: action,
    ));
  }

  Future<void> _openCard(BoardCard card) async {
    final move = await Navigator.of(context).push<Move>(MaterialPageRoute(
      builder: (_) => CardScreen(
        card: card,
        board: widget.board,
        stages: _snapshot?.stages ?? const [],
        onSessionEnded: widget.onSessionEnded,
        openDocument: widget.openDocument,
        today: widget.today,
      ),
    ));
    if (move != null && mounted) {
      await _run(card, move);
    }
  }

  /// Dropping a card on a column, as on Windows: one likely move runs at once, otherwise choose.
  Future<void> _dropped(BoardCard card, String stage) async {
    final (moves, reason) = card.dropChoices(stage);
    if (moves.isEmpty) {
      if (reason.isNotEmpty) {
        _notify(reason, error: true);
      }
      return;
    }
    final move = moves.length == 1 && moves.single.finished <= 1
        ? moves.single
        : await chooseMove(context, card, moves);
    if (move != null && mounted) {
      await _run(card, move);
    }
  }

  Future<void> _run(BoardCard card, Move move) async {
    final title = partTitle(card);
    final previous = card.location;
    setState(() => _busy = true);
    try {
      await applyMove(widget.board, card, move);
      await _reload();
      if (mounted) {
        _notify('$title: ${move.done}.',
            action: SnackBarAction(label: 'Undo', onPressed: () => _undo(card.lineId, move, previous, title)));
      }
    } on ApiException catch (error) {
      _failed(error);
    } finally {
      if (mounted) {
        setState(() => _busy = false);
      }
    }
  }

  Future<void> _undo(String lineId, Move move, String previous, String title) async {
    setState(() => _busy = true);
    try {
      await undoMove(widget.board, lineId, move, previous);
      await _reload();
      if (mounted) {
        _notify('$title: undone (${move.done}).');
      }
    } on ApiException catch (error) {
      _failed(error);
    } finally {
      if (mounted) {
        setState(() => _busy = false);
      }
    }
  }

  void _failed(ApiException error) {
    if (error.status == 401) {
      widget.onSessionEnded();
      return;
    }
    if (mounted) {
      _notify(error.message, error: true);
      _reload();
    }
  }

  @override
  Widget build(BuildContext context) {
    final snapshot = _snapshot;
    if (snapshot == null) {
      return Scaffold(
        appBar: AppBar(title: const Text('Shop Board')),
        body: Center(
          child: _error.isEmpty
              ? const CircularProgressIndicator()
              : Padding(
                  padding: const EdgeInsets.all(24),
                  child: Column(mainAxisSize: MainAxisSize.min, children: [
                    Text(_error, textAlign: TextAlign.center),
                    const SizedBox(height: 12),
                    OutlinedButton(onPressed: _reload, child: const Text('Try Again')),
                  ]),
                ),
        ),
      );
    }
    final dragging = _dragging;
    final shown = snapshot.shown(_filter, widget.today());
    List<BoardCard> at(String stage) => [for (final card in shown) if (card.location == stage) card];
    return DefaultTabController(
      length: snapshot.stages.length,
      child: Scaffold(
        appBar: AppBar(
          title: const Text('Shop Board'),
          actions: [IconButton(tooltip: 'Refresh', icon: const Icon(Icons.refresh), onPressed: _busy ? null : _reload)],
          bottom: PreferredSize(
            preferredSize: const Size.fromHeight(filterBarHeight + kTextTabBarHeight),
            child: Column(
              children: [
                _filterBar(snapshot),
                TabBar(
                  isScrollable: true,
                  tabAlignment: TabAlignment.start,
                  tabs: [
                    for (final stage in snapshot.stages)
                      Tab(
                        child: Row(mainAxisSize: MainAxisSize.min, children: [
                          ColorDot(color: Color(workCenterColor(stage))),
                          const SizedBox(width: 6),
                          Text('$stage (${at(stage).length})'),
                        ]),
                      ),
                  ],
                ),
              ],
            ),
          ),
        ),
        body: Stack(
          children: [
            TabBarView(
              children: [
                for (final stage in snapshot.stages)
                  RefreshIndicator(onRefresh: _reload, child: _column(at(stage))),
              ],
            ),
            if (_busy) const Positioned(left: 0, right: 0, top: 0, child: LinearProgressIndicator()),
            if (dragging != null)
              Positioned.fill(
                child: DropGrid(card: dragging, stages: snapshot.stages, onDrop: (stage) => _dropped(dragging, stage)),
              ),
          ],
        ),
      ),
    );
  }

  Widget _filterBar(BoardSnapshot snapshot) {
    final customer = _filter.customer;
    return SizedBox(
      height: filterBarHeight,
      child: Column(
        children: [
          Padding(
            padding: const EdgeInsets.fromLTRB(12, 0, 12, 4),
            child: TextField(
              controller: _search,
              textInputAction: TextInputAction.search,
              decoration: InputDecoration(
                isDense: true,
                filled: true,
                hintText: 'Search part, PO, customer, invoice or comment',
                prefixIcon: const Icon(Icons.search),
                suffixIcon: _search.text.isEmpty
                    ? null
                    : IconButton(
                        tooltip: 'Clear search',
                        icon: const Icon(Icons.clear),
                        onPressed: () => setState(() {
                          _search.clear();
                          _filter = _filter.copyWith(search: '');
                        }),
                      ),
                border: const OutlineInputBorder(),
              ),
              onChanged: (text) => setState(() => _filter = _filter.copyWith(search: text)),
            ),
          ),
          SizedBox(
            height: 44,
            child: Padding(
              padding: const EdgeInsets.symmetric(horizontal: 12),
              child: Row(
                children: [
                  Flexible(
                    child: InputChip(
                      avatar: const Icon(Icons.business, size: 18),
                      label: Text(customer.isEmpty ? 'Any customer' : customer, overflow: TextOverflow.ellipsis),
                      selected: customer.isNotEmpty,
                      onPressed: () => _chooseCustomer(snapshot),
                      deleteButtonTooltipMessage: 'Any customer',
                      onDeleted: customer.isEmpty ? null : () => setState(() => _filter = _filter.copyWith(customer: '')),
                    ),
                  ),
                  const SizedBox(width: 8),
                  Flexible(
                    child: InputChip(
                      avatar: const Icon(Icons.filter_list, size: 18),
                      label: Text(_filter.quick.label, overflow: TextOverflow.ellipsis),
                      selected: _filter.quick != QuickFilter.all,
                      onPressed: _chooseQuick,
                      deleteButtonTooltipMessage: 'Show all cards',
                      onDeleted: _filter.quick == QuickFilter.all
                          ? null
                          : () => setState(() => _filter = _filter.copyWith(quick: QuickFilter.all)),
                    ),
                  ),
                ],
              ),
            ),
          ),
        ],
      ),
    );
  }

  Future<void> _chooseQuick() async {
    final choice = await showModalBottomSheet<QuickFilter>(
      context: context,
      builder: (context) => SafeArea(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            for (final quick in QuickFilter.values)
              ListTile(
                leading: Icon(quick == _filter.quick ? Icons.radio_button_checked : Icons.radio_button_unchecked),
                title: Text(quick.label),
                onTap: () => Navigator.pop(context, quick),
              ),
          ],
        ),
      ),
    );
    if (choice != null && mounted) {
      setState(() => _filter = _filter.copyWith(quick: choice));
    }
  }

  Future<void> _chooseCustomer(BoardSnapshot snapshot) async {
    final choice = await showModalBottomSheet<String>(
      context: context,
      isScrollControlled: true,
      builder: (context) => SafeArea(
        child: ConstrainedBox(
          constraints: BoxConstraints(maxHeight: MediaQuery.sizeOf(context).height * 0.7),
          child: ListView(
            shrinkWrap: true,
            children: [
              ListTile(leading: const Icon(Icons.clear_all), title: const Text('Any customer'), onTap: () => Navigator.pop(context, '')),
              for (final name in snapshot.customers)
                ListTile(title: Text(name), selected: name == _filter.customer, onTap: () => Navigator.pop(context, name)),
            ],
          ),
        ),
      ),
    );
    if (choice != null && mounted) {
      setState(() => _filter = _filter.copyWith(customer: choice));
    }
  }

  Widget _column(List<BoardCard> cards) {
    final today = widget.today();
    final empty = _filter.isActive ? 'No matching cards here.' : 'No cards here.';
    return ListView(
      padding: const EdgeInsets.fromLTRB(8, 8, 8, 24),
      children: [
        Padding(
          padding: const EdgeInsets.fromLTRB(4, 0, 4, 8),
          child: Text(cards.isEmpty ? empty : dragHint, style: Theme.of(context).textTheme.bodySmall),
        ),
        for (final card in cards)
          LongPressDraggable<BoardCard>(
            data: card,
            maxSimultaneousDrags: _busy ? 0 : 1,
            hapticFeedbackOnStart: true,
            onDragStarted: () => setState(() => _dragging = card),
            onDragEnd: (_) => setState(() => _dragging = null),
            feedback: Material(
              color: Colors.transparent,
              child: SizedBox(
                width: min(MediaQuery.sizeOf(context).width - 48, 420),
                child: Opacity(opacity: 0.9, child: BoardCardView(card: card, today: today, elevation: 8)),
              ),
            ),
            childWhenDragging: Opacity(opacity: 0.3, child: BoardCardView(card: card, today: today)),
            child: BoardCardView(card: card, today: today, onTap: _busy ? null : () => _openCard(card)),
          ),
      ],
    );
  }
}

/// Every column as a drop target while a card is dragged; columns it can't go to say why.
class DropGrid extends StatelessWidget {
  const DropGrid({super.key, required this.card, required this.stages, required this.onDrop});

  final BoardCard card;
  final List<String> stages;
  final void Function(String stage) onDrop;

  @override
  Widget build(BuildContext context) {
    return ColoredBox(
      color: Colors.black.withValues(alpha: 0.6),
      child: SafeArea(
        child: Padding(
          padding: const EdgeInsets.all(8),
          child: LayoutBuilder(builder: (context, constraints) {
            final rows = (stages.length / 2).ceil();
            const gap = 8.0;
            final height = max((constraints.maxHeight - gap * (rows - 1)) / rows, 48.0);
            return Wrap(
              spacing: gap,
              runSpacing: gap,
              children: [
                for (final stage in stages)
                  SizedBox(
                    width: (constraints.maxWidth - gap) / 2,
                    height: height,
                    child: _target(context, stage),
                  ),
              ],
            );
          }),
        ),
      ),
    );
  }

  Widget _target(BuildContext context, String stage) {
    final (moves, reason) = card.dropChoices(stage);
    final here = stage == card.location;
    final note = here
        ? 'Here now'
        : moves.isEmpty
            ? reason
            : moves.length == 1
                ? moves.single.label
                : '${moves.length} choices';
    return DragTarget<BoardCard>(
      onWillAcceptWithDetails: (_) => !here,
      onAcceptWithDetails: (_) => onDrop(stage),
      builder: (context, candidates, _) {
        final hovering = candidates.isNotEmpty;
        return Opacity(
          opacity: here || moves.isEmpty ? 0.45 : 1,
          child: AnimatedContainer(
            duration: const Duration(milliseconds: 120),
            padding: const EdgeInsets.all(10),
            decoration: BoxDecoration(
              color: Color(workCenterColor(stage)),
              borderRadius: BorderRadius.circular(10),
              border: Border.all(color: Colors.white, width: hovering ? 4 : 1),
            ),
            child: Column(
              mainAxisAlignment: MainAxisAlignment.center,
              children: [
                Text(stage, style: const TextStyle(color: Colors.white, fontSize: 18, fontWeight: FontWeight.w700)),
                const SizedBox(height: 4),
                Flexible(
                  child: Text(
                    note,
                    textAlign: TextAlign.center,
                    maxLines: 3,
                    overflow: TextOverflow.ellipsis,
                    style: const TextStyle(color: Colors.white, fontSize: 12),
                  ),
                ),
              ],
            ),
          ),
        );
      },
    );
  }
}

/// The Windows board's choice menu as a sheet: which move to make, or cancel.
Future<Move?> chooseMove(BuildContext context, BoardCard card, List<Move> moves) => showModalBottomSheet<Move>(
      context: context,
      builder: (context) => SafeArea(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            ListTile(title: Text('${card.partNumber}: ${card.location} → ${moves.first.station}'), dense: true),
            for (final move in moves)
              ListTile(
                leading: Icon(move.kind == 'relocate' ? Icons.open_with : Icons.check_circle_outline),
                title: Text(move.label),
                onTap: () => Navigator.pop(context, move),
              ),
            ListTile(leading: const Icon(Icons.close), title: const Text('Cancel'), onTap: () => Navigator.pop(context)),
          ],
        ),
      ),
    );

String partTitle(BoardCard card) => 'Part ${card.partNumber}${card.revision.isEmpty ? '' : ' Rev ${card.revision}'}';

/// A history entry (`UTC time`, two spaces, `action: detail`) with its time in this phone's time zone.
String historyLine(String entry) {
  final split = entry.indexOf('  ');
  final when = split < 0 ? null : DateTime.tryParse(entry.substring(0, split));
  if (when == null) {
    return entry;
  }
  final local = when.toLocal();
  String two(int value) => value.toString().padLeft(2, '0');
  return '${local.year}-${two(local.month)}-${two(local.day)} ${two(local.hour)}:${two(local.minute)}  '
      '${entry.substring(split + 2)}';
}

String orderLine(BoardCard card) => [
      card.isComponentJob
          ? 'Component of ${card.assemblyPartNumber.isEmpty ? 'an assembly' : card.assemblyPartNumber}'
          : 'PO ${card.displayNumber} · Line ${card.lineNumber}',
      card.customer,
    ].join(' · ');

/// `kanban_board.due_text`: the quantity and due date, with how soon or late it is this week.
(String, bool) dueText(BoardCard card, DateTime today) {
  final text = 'Qty ${card.quantity} · Due ${card.dueDate.isEmpty ? '?' : card.dueDate}';
  final days = card.daysUntilDue(today);
  if (days == null || days > 7 || finishedStages.contains(card.location)) {
    return (text, false);
  }
  if (days < 0) {
    return ('$text · ${-days} d late', true);
  }
  return ('$text · ${days == 0 ? 'today' : '$days d'}', false);
}

String nextText(BoardCard card) {
  final step = card.current;
  if (card.moveBlock.isNotEmpty) {
    return card.moveBlock;
  }
  if (step == null) {
    return card.steps.isEmpty ? 'No operations in the route' : 'Route finished';
  }
  return 'Op ${step.operationNumber} ${step.opType}${step.description.isEmpty ? '' : ': ${step.description}'}';
}

class ColorDot extends StatelessWidget {
  const ColorDot({super.key, required this.color, this.size = 10});

  final Color color;
  final double size;

  @override
  Widget build(BuildContext context) =>
      Container(width: size, height: size, decoration: BoxDecoration(color: color, shape: BoxShape.circle));
}

/// A card as on the Windows board: a header in the color of the work center it goes to next, the route as
/// colored bars, and its border showing late (amber), route needs review (amber) or ready to deliver (green).
class BoardCardView extends StatelessWidget {
  const BoardCardView({super.key, required this.card, required this.today, this.onTap, this.elevation = 1});

  final BoardCard card;
  final DateTime today;
  final VoidCallback? onTap;
  final double elevation;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final state = card.state(today);
    final border = switch (state) {
      CardState.late || CardState.blocked => const BorderSide(color: warningColor, width: 2),
      CardState.ready => const BorderSide(color: readyColor, width: 2),
      CardState.plain => BorderSide(color: theme.colorScheme.outlineVariant),
    };
    final (due, late) = dueText(card, today);
    return Card(
      elevation: elevation,
      clipBehavior: Clip.antiAlias,
      margin: const EdgeInsets.only(bottom: 8),
      shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(8), side: border),
      child: InkWell(
        onTap: onTap,
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Container(
              color: Color(card.color),
              padding: const EdgeInsets.fromLTRB(12, 8, 12, 8),
              child: Row(
                children: [
                  Expanded(
                    child: Text(
                      partTitle(card),
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(color: Colors.white, fontWeight: FontWeight.w700, fontSize: 16),
                    ),
                  ),
                  if (card.canAdvance)
                    Text('→ ${card.nextLocation}', style: const TextStyle(color: Colors.white, fontSize: 13)),
                ],
              ),
            ),
            Padding(
              padding: const EdgeInsets.fromLTRB(12, 8, 12, 10),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(orderLine(card), style: theme.textTheme.bodySmall),
                  Text(
                    due,
                    style: late ? const TextStyle(color: warningColor, fontWeight: FontWeight.w700) : theme.textTheme.bodyMedium,
                  ),
                  const SizedBox(height: 2),
                  Text(
                    nextText(card),
                    maxLines: 2,
                    overflow: TextOverflow.ellipsis,
                    style: state == CardState.blocked ? const TextStyle(color: warningColor) : null,
                  ),
                  if (card.steps.isNotEmpty) ...[
                    const SizedBox(height: 8),
                    RouteStrip(card: card),
                  ],
                ],
              ),
            ),
          ],
        ),
      ),
    );
  }
}

/// One short bar per operation: finished in its work-center color, the current one highlighted.
class RouteStrip extends StatelessWidget {
  const RouteStrip({super.key, required this.card});

  final BoardCard card;

  @override
  Widget build(BuildContext context) {
    final colors = Theme.of(context).colorScheme;
    return Row(
      children: [
        for (final (index, step) in card.steps.indexed) ...[
          if (index > 0) const SizedBox(width: 3),
          Expanded(
            child: Container(
              height: 6,
              decoration: BoxDecoration(
                color: step.completed
                    ? Color(workCenterColor(step.station))
                    : index == card.currentIndex
                        ? colors.primary
                        : colors.outlineVariant,
                borderRadius: BorderRadius.circular(2),
              ),
            ),
          ),
        ],
      ],
    );
  }
}

/// One card: Start / Finish, Move to a column, its travelers and drawings, route and history.
/// Returns the chosen move; the board makes it, so it can offer Undo.
class CardScreen extends StatefulWidget {
  const CardScreen({
    super.key,
    required this.card,
    required this.board,
    required this.stages,
    required this.onSessionEnded,
    required this.openDocument,
    this.today = DateTime.now,
  });

  final BoardCard card;
  final BoardService board;
  final List<String> stages;
  final VoidCallback onSessionEnded;
  final DocumentOpener openDocument;
  final Clock today;

  @override
  State<CardScreen> createState() => _CardScreenState();
}

class _CardScreenState extends State<CardScreen> {
  List<BoardDocument>? _documents;
  String _documentsNote = '';
  List<String>? _history;
  String _historyNote = '';
  String _error = '';
  bool _busy = false;

  @override
  void initState() {
    super.initState();
    _loadDocuments();
    _loadHistory();
  }

  void _failed(ApiException error, void Function(String message) show) {
    if (error.status == 401) {
      widget.onSessionEnded();
    } else if (mounted) {
      setState(() => show(error.message));
    }
  }

  Future<void> _loadDocuments() async {
    try {
      final documents = await widget.board.documents(widget.card);
      if (mounted) {
        setState(() {
          _documents = documents;
          _documentsNote = documents.isEmpty ? 'No saved traveler or drawing for this card.' : '';
        });
      }
    } on ApiException catch (error) {
      _failed(error, (message) => _documentsNote = message);
    }
  }

  Future<void> _loadHistory() async {
    try {
      final history = await widget.board.history(widget.card);
      if (mounted) {
        setState(() {
          _history = history;
          _historyNote = history.isEmpty ? 'No board history yet.' : '';
        });
      }
    } on ApiException catch (error) {
      _failed(error, (message) => _historyNote = message);
    }
  }

  Future<void> _open(BoardDocument document) async {
    setState(() {
      _busy = true;
      _error = '';
    });
    try {
      final data = await widget.board.download(document);
      if (mounted) {
        await widget.openDocument(context, document.name, data);
      }
    } on ApiException catch (error) {
      _failed(error, (message) => _error = message);
    } finally {
      if (mounted) {
        setState(() => _busy = false);
      }
    }
  }

  Future<void> _moveTo() async {
    final card = widget.card;
    final stage = await showModalBottomSheet<String>(
      context: context,
      isScrollControlled: true,
      builder: (context) => SafeArea(
        child: ListView(
          shrinkWrap: true,
          children: [
            const ListTile(title: Text('Move to column'), dense: true),
            for (final stage in widget.stages)
              if (stage != card.location) _stageTile(context, card, stage),
          ],
        ),
      ),
    );
    if (stage == null || !mounted) {
      return;
    }
    final (moves, _) = card.dropChoices(stage);
    final move = moves.length == 1 && moves.single.finished <= 1 ? moves.single : await chooseMove(context, card, moves);
    if (move != null && mounted) {
      Navigator.of(context).pop(move);
    }
  }

  Widget _stageTile(BuildContext context, BoardCard card, String stage) {
    final (moves, reason) = card.dropChoices(stage);
    return ListTile(
      enabled: moves.isNotEmpty,
      leading: ColorDot(color: Color(workCenterColor(stage)), size: 14),
      title: Text(stage),
      subtitle: Text(moves.isEmpty ? reason : moves.map((move) => move.label).join('\n')),
      onTap: () => Navigator.pop(context, stage),
    );
  }

  @override
  Widget build(BuildContext context) {
    final card = widget.card;
    final move = card.nextMove;
    final theme = Theme.of(context);
    final documents = _documents;
    final history = _history;
    return Scaffold(
      appBar: AppBar(
        title: Text(partTitle(card)),
        backgroundColor: Color(card.color),
        foregroundColor: Colors.white,
      ),
      body: ListView(
        padding: const EdgeInsets.all(16),
        children: [
          Text(orderLine(card)),
          Text(dueText(card, widget.today()).$1),
          Text('In ${card.location}', style: theme.textTheme.titleMedium),
          const SizedBox(height: 16),
          if (move != null)
            FilledButton(
              onPressed: _busy ? null : () => Navigator.of(context).pop(move),
              style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(56)),
              child: Text(move.label, textAlign: TextAlign.center),
            )
          else
            Text(card.blocked, style: card.moveBlock.isEmpty ? null : const TextStyle(color: warningColor)),
          const SizedBox(height: 8),
          OutlinedButton.icon(
            onPressed: _busy || card.moveBlock.isNotEmpty ? null : _moveTo,
            icon: const Icon(Icons.open_with),
            label: const Text('Move to Column...'),
            style: OutlinedButton.styleFrom(minimumSize: const Size.fromHeight(48)),
          ),
          if (_error.isNotEmpty) ...[
            const SizedBox(height: 8),
            Text(_error, style: TextStyle(color: theme.colorScheme.error)),
          ],
          const SizedBox(height: 16),
          Text('Documents', style: theme.textTheme.labelLarge),
          if (documents == null && _documentsNote.isEmpty) const LinearProgressIndicator(),
          if (_documentsNote.isNotEmpty) Text(_documentsNote),
          for (final document in documents ?? const <BoardDocument>[])
            ListTile(
              leading: Icon(document.isTraveler ? Icons.description_outlined : Icons.architecture),
              title: Text(document.name),
              subtitle: Text(document.isTraveler ? 'Traveler' : document.category),
              enabled: !_busy,
              onTap: () => _open(document),
            ),
          const SizedBox(height: 16),
          Text('Route', style: theme.textTheme.labelLarge),
          for (final (index, step) in card.steps.indexed)
            ListTile(
              dense: true,
              leading: Icon(
                step.completed ? Icons.check_circle : (index == card.currentIndex ? Icons.play_circle : Icons.radio_button_unchecked),
                color: step.completed ? Color(workCenterColor(step.station)) : null,
              ),
              title: Text('Op ${step.operationNumber} ${step.opType}'),
              subtitle: Text([step.station, if (step.description.isNotEmpty) step.description].join(' · ')),
            ),
          const SizedBox(height: 16),
          Text('History', style: theme.textTheme.labelLarge),
          if (history == null && _historyNote.isEmpty) const LinearProgressIndicator(),
          if (_historyNote.isNotEmpty) Text(_historyNote),
          for (final entry in history ?? const <String>[])
            Padding(padding: const EdgeInsets.symmetric(vertical: 2), child: Text(historyLine(entry), style: theme.textTheme.bodySmall)),
          if (_busy) const LinearProgressIndicator(),
        ],
      ),
    );
  }
}
