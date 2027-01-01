import 'dart:async';

import 'package:material_ui/material_ui.dart';

import '../api/api_client.dart';
import '../api/clients_api.dart';

typedef Clock = DateTime Function();

String _time(DateTime when) => '${when.hour.toString().padLeft(2, '0')}:${when.minute.toString().padLeft(2, '0')}';

/// Choose the client you're talking with.
class ClientPickerScreen extends StatefulWidget {
  const ClientPickerScreen({
    super.key,
    required this.clients,
    required this.author,
    required this.onSessionEnded,
    this.now = DateTime.now,
  });

  final ClientsService clients;
  final String author;
  final VoidCallback onSessionEnded;
  final Clock now;

  @override
  State<ClientPickerScreen> createState() => _ClientPickerScreenState();
}

class _ClientPickerScreenState extends State<ClientPickerScreen> {
  List<ClientSummary>? _clients;
  String _search = '';
  String _error = '';

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    try {
      final clients = await widget.clients.clients();
      if (mounted) {
        setState(() => _clients = clients);
      }
    } on ApiException catch (error) {
      if (error.status == 401) {
        widget.onSessionEnded();
      } else if (mounted) {
        setState(() => _error = error.message);
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    final clients = _clients;
    final shown = clients?.where((client) => client.matches(_search)).toList() ?? const <ClientSummary>[];
    return Scaffold(
      appBar: AppBar(title: const Text('Client Notes')),
      body: Column(
        children: [
          Padding(
            padding: const EdgeInsets.all(12),
            child: TextField(
              decoration: const InputDecoration(prefixIcon: Icon(Icons.search), labelText: 'Find a client'),
              onChanged: (value) => setState(() => _search = value),
            ),
          ),
          if (_error.isNotEmpty) Padding(padding: const EdgeInsets.all(12), child: Text(_error)),
          if (clients == null && _error.isEmpty) const LinearProgressIndicator(),
          Expanded(
            child: ListView.builder(
              itemCount: shown.length,
              itemBuilder: (context, index) {
                final client = shown[index];
                return ListTile(
                  title: Text(client.name),
                  subtitle: Text([if (client.code.isNotEmpty) client.code, if (client.city.isNotEmpty) client.city].join(' · ')),
                  onTap: () => Navigator.of(context).push(MaterialPageRoute(
                    builder: (_) => ClientNotesScreen(
                      clients: widget.clients,
                      client: client,
                      author: widget.author,
                      onSessionEnded: widget.onSessionEnded,
                      now: widget.now,
                    ),
                  )),
                );
              },
            ),
          ),
        ],
      ),
    );
  }
}

/// One client's notes, newest first, and a button to start a new one.
class ClientNotesScreen extends StatefulWidget {
  const ClientNotesScreen({
    super.key,
    required this.clients,
    required this.client,
    required this.author,
    required this.onSessionEnded,
    this.now = DateTime.now,
  });

  final ClientsService clients;
  final ClientSummary client;
  final String author;
  final VoidCallback onSessionEnded;
  final Clock now;

  @override
  State<ClientNotesScreen> createState() => _ClientNotesScreenState();
}

class _ClientNotesScreenState extends State<ClientNotesScreen> {
  List<NoteFile>? _notes;
  String _error = '';

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    try {
      final notes = await widget.clients.notes(widget.client);
      if (mounted) {
        setState(() {
          _notes = notes;
          _error = '';
        });
      }
    } on ApiException catch (error) {
      _failed(error);
    }
  }

  void _failed(ApiException error) {
    if (error.status == 401) {
      widget.onSessionEnded();
    } else if (mounted) {
      setState(() => _error = error.message);
    }
  }

  Future<void> _edit({NoteFile? note}) async {
    var text = '';
    SavedNote? saved;
    if (note != null) {
      try {
        (text, saved) = await widget.clients.readNote(note);
      } on ApiException catch (error) {
        _failed(error);
        return;
      }
    }
    if (!mounted) {
      return;
    }
    await Navigator.of(context).push(MaterialPageRoute(
      builder: (_) => NoteEditorScreen(
        clients: widget.clients,
        client: widget.client,
        author: widget.author,
        onSessionEnded: widget.onSessionEnded,
        title: note?.title,
        text: text,
        saved: saved,
        now: widget.now,
      ),
    ));
    await _load();
  }

  @override
  Widget build(BuildContext context) {
    final notes = _notes;
    return Scaffold(
      appBar: AppBar(title: Text(widget.client.name)),
      floatingActionButton: FloatingActionButton.extended(
        onPressed: () => _edit(),
        icon: const Icon(Icons.edit_note),
        label: const Text('New Note'),
      ),
      body: ListView(
        children: [
          if (_error.isNotEmpty) Padding(padding: const EdgeInsets.all(16), child: Text(_error)),
          if (notes == null && _error.isEmpty) const LinearProgressIndicator(),
          if (notes != null && notes.isEmpty)
            const Padding(padding: EdgeInsets.all(24), child: Text('No notes for this client yet.')),
          for (final note in notes ?? const <NoteFile>[])
            ListTile(leading: const Icon(Icons.description_outlined), title: Text(note.title), onTap: () => _edit(note: note)),
        ],
      ),
    );
  }
}

/// Type while you talk; the note saves a few seconds after you stop typing and when you leave.
class NoteEditorScreen extends StatefulWidget {
  const NoteEditorScreen({
    super.key,
    required this.clients,
    required this.client,
    required this.author,
    required this.onSessionEnded,
    this.title,
    this.text = '',
    this.saved,
    this.now = DateTime.now,
    this.autosaveDelay = const Duration(seconds: 4),
  });

  final ClientsService clients;
  final ClientSummary client;
  final String author;
  final VoidCallback onSessionEnded;
  final String? title;
  final String text;

  /// The note as last read or saved; null for a new note.
  final SavedNote? saved;
  final Clock now;
  final Duration autosaveDelay;

  @override
  State<NoteEditorScreen> createState() => _NoteEditorScreenState();
}

class _NoteEditorScreenState extends State<NoteEditorScreen> {
  late final _controller = TextEditingController(text: widget.text);
  late final DateTime _started = widget.now();
  late SavedNote? _saved = widget.saved;
  late String _savedText = widget.text;
  Timer? _timer;
  Future<bool>? _saving;
  String _status = '';
  bool _failed = false;

  bool get _dirty => _controller.text != _savedText;

  @override
  void dispose() {
    _timer?.cancel();
    _controller.dispose();
    super.dispose();
  }

  void _changed(String _) {
    _timer?.cancel();
    _timer = Timer(widget.autosaveDelay, _save);
    setState(() => _status = '');
  }

  /// Saves what is typed now; waits for a save already running first, so saves never overlap.
  Future<bool> _save() async {
    _timer?.cancel();
    while (_saving != null) {
      await _saving;
    }
    final saving = _write(_controller.text);
    _saving = saving;
    try {
      return await saving;
    } finally {
      _saving = null;
    }
  }

  Future<bool> _write(String text) async {
    if (text == _savedText || (_saved == null && text.trim().isEmpty)) {
      return true;
    }
    _show('Saving...');
    var note = '';
    try {
      final saved = _saved;
      if (saved == null) {
        _saved = await widget.clients.addNote(widget.client, widget.author, _started, text);
      } else {
        try {
          _saved = await widget.clients.replaceNote(saved, text);
        } on ApiException catch (error) {
          if (error.status != 412) {
            rethrow;
          }
          // Someone else changed this note; keep both rather than overwrite theirs.
          _saved = await widget.clients.addNote(widget.client, widget.author, widget.now(), text);
          note = ' Someone else changed that note, so yours was saved as a new note.';
        }
      }
      _savedText = text;
      _show('Saved ${_time(widget.now())}.$note');
      return true;
    } on ApiException catch (error) {
      if (error.status == 401) {
        widget.onSessionEnded();
      }
      _show('Not saved: ${error.message}', failed: true);
      return false;
    }
  }

  void _show(String status, {bool failed = false}) {
    if (mounted) {
      setState(() {
        _status = status;
        _failed = failed;
      });
    }
  }

  Future<void> _leave() async {
    if (await _save() || !mounted) {
      if (mounted) {
        Navigator.of(context).pop();
      }
      return;
    }
    final leave = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('Note Not Saved'),
        content: const Text('Your note could not be saved. Leave anyway and lose the unsaved text?'),
        actions: [
          TextButton(onPressed: () => Navigator.pop(context, false), child: const Text('Stay')),
          TextButton(onPressed: () => Navigator.pop(context, true), child: const Text('Leave')),
        ],
      ),
    );
    if (leave == true && mounted) {
      _savedText = _controller.text;
      Navigator.of(context).pop();
    }
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return PopScope(
      canPop: !_dirty,
      onPopInvokedWithResult: (popped, _) {
        if (!popped) {
          _leave();
        }
      },
      child: Scaffold(
        appBar: AppBar(
          title: Text(widget.title ?? 'New Note · ${widget.client.name}', overflow: TextOverflow.ellipsis),
          actions: [TextButton(onPressed: _save, child: const Text('Save'))],
        ),
        body: Padding(
          padding: const EdgeInsets.all(12),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Expanded(
                child: TextField(
                  controller: _controller,
                  autofocus: widget.saved == null,
                  expands: true,
                  maxLines: null,
                  minLines: null,
                  keyboardType: TextInputType.multiline,
                  textCapitalization: TextCapitalization.sentences,
                  textAlignVertical: TextAlignVertical.top,
                  decoration: const InputDecoration(hintText: 'Notes from your conversation', border: OutlineInputBorder()),
                  onChanged: _changed,
                ),
              ),
              const SizedBox(height: 8),
              Text(
                _status,
                style: TextStyle(color: _failed ? theme.colorScheme.error : theme.colorScheme.onSurfaceVariant),
              ),
            ],
          ),
        ),
      ),
    );
  }
}
