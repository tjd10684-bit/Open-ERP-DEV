import 'package:material_ui/material_ui.dart';

import '../api/api_client.dart';
import '../api/clients_api.dart';

/// Add a new client (or supplier) and the person you're talking with.
class NewContactScreen extends StatefulWidget {
  const NewContactScreen({super.key, required this.clients, required this.onSessionEnded, required this.openNotes});

  final ClientsService clients;
  final VoidCallback onSessionEnded;

  /// Opens the notes of the client just saved.
  final void Function(ClientSummary client) openNotes;

  @override
  State<NewContactScreen> createState() => _NewContactScreenState();
}

class _NewContactScreenState extends State<NewContactScreen> {
  final _fields = {
    for (final key in ['name', 'code', 'phone', 'email', 'street', 'city', 'state', 'zip', 'person', 'title', 'personPhone', 'personEmail'])
      key: TextEditingController(),
  };
  bool _isCustomer = true;
  bool _isSupplier = false;
  bool _busy = false;
  String _error = '';
  ClientSummary? _saved;

  @override
  void dispose() {
    for (final field in _fields.values) {
      field.dispose();
    }
    super.dispose();
  }

  String _value(String key) => _fields[key]!.text.trim();

  NewContact get _contact => NewContact(
        name: _value('name'),
        code: _value('code'),
        phone: _value('phone'),
        email: _value('email'),
        street: _value('street'),
        city: _value('city'),
        state: _value('state'),
        zip: _value('zip'),
        isCustomer: _isCustomer,
        isSupplier: _isSupplier,
        personName: _value('person'),
        personTitle: _value('title'),
        personPhone: _value('personPhone'),
        personEmail: _value('personEmail'),
      );

  Future<void> _save() async {
    final contact = _contact;
    if (contact.name.isEmpty) {
      setState(() => _error = 'Enter a Name before saving.');
      return;
    }
    if (!contact.isCustomer && !contact.isSupplier) {
      setState(() => _error = 'Select Customer, Supplier, or both before saving.');
      return;
    }
    setState(() {
      _busy = true;
      _error = '';
    });
    try {
      final existing = (await widget.clients.clients()).where((client) =>
          client.name.toLowerCase() == contact.name.toLowerCase() ||
          (contact.code.isNotEmpty && client.code.toLowerCase() == contact.code.toLowerCase()));
      if (existing.isNotEmpty && !await _confirmDuplicate(existing.first)) {
        return;
      }
      final saved = await widget.clients.createContact(contact);
      if (mounted) {
        setState(() => _saved = saved);
      }
    } on ApiException catch (error) {
      if (error.status == 401) {
        widget.onSessionEnded();
      } else if (mounted) {
        setState(() => _error = error.message);
      }
    } finally {
      if (mounted) {
        setState(() => _busy = false);
      }
    }
  }

  Future<bool> _confirmDuplicate(ClientSummary match) async {
    final label = match.code.isEmpty ? match.name : '${match.name} (${match.code})';
    final choice = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('Already in Contacts?'),
        content: Text('$label is already saved. Save another contact anyway?'),
        actions: [
          TextButton(onPressed: () => Navigator.pop(context, false), child: const Text('Cancel')),
          TextButton(onPressed: () => Navigator.pop(context, true), child: const Text('Save Anyway')),
        ],
      ),
    );
    return choice == true;
  }

  void _another() => setState(() {
        for (final field in _fields.values) {
          field.clear();
        }
        _isCustomer = true;
        _isSupplier = false;
        _saved = null;
      });

  Widget _field(String key, String label, {TextInputType? type, String? hint}) => Padding(
        padding: const EdgeInsets.only(bottom: 8),
        child: TextField(
          controller: _fields[key],
          enabled: !_busy,
          keyboardType: type,
          textCapitalization: type == null ? TextCapitalization.words : TextCapitalization.none,
          decoration: InputDecoration(labelText: label, helperText: hint),
        ),
      );

  @override
  Widget build(BuildContext context) {
    final saved = _saved;
    if (saved != null) {
      return Scaffold(
        appBar: AppBar(title: const Text('New Contact')),
        body: ListView(
          padding: const EdgeInsets.all(20),
          children: [
            Text('Saved ${saved.name}.', style: Theme.of(context).textTheme.titleLarge),
            if (saved.code.isEmpty)
              const Padding(
                padding: EdgeInsets.only(top: 8),
                child: Text('Notes need a Contact Code. Add one in Contact Registry on the desktop to keep notes here.'),
              ),
            const SizedBox(height: 20),
            FilledButton.icon(
              onPressed: saved.code.isEmpty ? null : () => widget.openNotes(saved),
              icon: const Icon(Icons.edit_note),
              label: const Text('Take Notes'),
              style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(56)),
            ),
            const SizedBox(height: 12),
            OutlinedButton(onPressed: _another, child: const Text('Add Another Contact')),
          ],
        ),
      );
    }
    final theme = Theme.of(context);
    return Scaffold(
      appBar: AppBar(title: const Text('New Contact')),
      body: ListView(
        padding: const EdgeInsets.all(16),
        children: [
          _field('name', 'Name *'),
          _field('code', 'Contact Code', hint: 'A short code such as ACME. Needed to keep notes and files.'),
          CheckboxListTile(
            title: const Text('Customer'),
            value: _isCustomer,
            onChanged: _busy ? null : (value) => setState(() => _isCustomer = value ?? false),
          ),
          CheckboxListTile(
            title: const Text('Supplier'),
            value: _isSupplier,
            onChanged: _busy ? null : (value) => setState(() => _isSupplier = value ?? false),
          ),
          _field('phone', 'Phone', type: TextInputType.phone),
          _field('email', 'Email', type: TextInputType.emailAddress),
          _field('street', 'Street Address'),
          _field('city', 'City'),
          _field('state', 'State'),
          _field('zip', 'ZIP', type: TextInputType.streetAddress),
          const SizedBox(height: 8),
          Text('Person you talked with', style: theme.textTheme.labelLarge),
          _field('person', 'Name'),
          _field('title', 'Title'),
          _field('personPhone', 'Phone', type: TextInputType.phone),
          _field('personEmail', 'Email', type: TextInputType.emailAddress),
          if (_error.isNotEmpty) Text(_error, style: TextStyle(color: theme.colorScheme.error)),
          const SizedBox(height: 12),
          FilledButton(
            onPressed: _busy ? null : _save,
            style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(56)),
            child: const Text('Save Contact'),
          ),
        ],
      ),
    );
  }
}
