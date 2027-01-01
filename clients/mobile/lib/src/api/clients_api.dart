/// Contacts and client notes through the existing server routes.
///
/// A note is a plain text file in the client's own folder, `NOTES/<date time> <author>.txt`, like a quote's
/// follow-up notepad. The server's file rules decide who may read and write it and audit every change.
library;

import 'dart:convert';

import 'package:crypto/crypto.dart';

import 'api_client.dart';

const notesFolder = 'NOTES';

String _text(Map data, String key) => data[key] is String ? data[key] as String : '';

class ClientSummary {
  const ClientSummary({required this.id, required this.name, required this.code, required this.city});

  factory ClientSummary.fromJson(Map data) =>
      ClientSummary(id: _text(data, 'id'), name: _text(data, 'name'), code: _text(data, 'customer_code'), city: _text(data, 'city'));

  final String id;
  final String name;
  final String code;
  final String city;

  bool matches(String search) {
    final text = search.trim().toLowerCase();
    return text.isEmpty || name.toLowerCase().contains(text) || code.toLowerCase().contains(text);
  }
}

class NewContact {
  const NewContact({
    required this.name,
    this.code = '',
    this.phone = '',
    this.email = '',
    this.street = '',
    this.city = '',
    this.state = '',
    this.zip = '',
    this.isCustomer = true,
    this.isSupplier = false,
    this.personName = '',
    this.personTitle = '',
    this.personPhone = '',
    this.personEmail = '',
  });

  final String name;
  final String code;
  final String phone;
  final String email;
  final String street;
  final String city;
  final String state;
  final String zip;
  final bool isCustomer;
  final bool isSupplier;
  final String personName;
  final String personTitle;
  final String personPhone;
  final String personEmail;

  bool get hasPerson => [personName, personTitle, personPhone, personEmail].any((value) => value.trim().isNotEmpty);

  /// `CustomerModel`; the server gives the record and its person their own ids.
  Map<String, Object?> toJson() => {
        'name': name.trim(),
        'customer_code': code.trim(),
        'street_address': street.trim(),
        'city': city.trim(),
        'state': state.trim(),
        'zip_code': zip.trim(),
        'phone': phone.trim(),
        'email': email.trim(),
        'is_customer': isCustomer,
        'is_supplier': isSupplier,
        'contacts': [
          if (hasPerson)
            {
              'entity_id': 'new',
              'name': personName.trim(),
              'title': personTitle.trim(),
              'phone': personPhone.trim(),
              'email': personEmail.trim(),
              'is_primary': true,
            },
        ],
      };
}

class NoteFile {
  const NoteFile(this.path);

  final String path;
  String get name => path.split('/').last;
  String get title => name.toLowerCase().endsWith('.txt') ? name.substring(0, name.length - 4) : name;
}

/// A saved note's text and the version read, so a later save can't overwrite someone else's change.
class SavedNote {
  const SavedNote(this.path, this.version);

  final String path;
  final String version;
}

abstract interface class ClientsService {
  Future<List<ClientSummary>> clients();
  Future<ClientSummary> createContact(NewContact contact);

  /// The client's notes, newest first; empty when there are none yet.
  Future<List<NoteFile>> notes(ClientSummary client);
  Future<(String, SavedNote)> readNote(NoteFile note);

  /// A new note file; makes the client's folder on first use.
  Future<SavedNote> addNote(ClientSummary client, String author, DateTime when, String text);
  Future<SavedNote> replaceNote(SavedNote note, String text);
}

/// A file name from the time and author, as Windows and the server accept it.
String noteName(DateTime when, String author) {
  String two(int value) => value.toString().padLeft(2, '0');
  final who = author.replaceAll(RegExp(r'[^A-Za-z0-9 .\-_]'), '').replaceAll(RegExp(r'\s+'), ' ').trim();
  final stamp = '${when.year}-${two(when.month)}-${two(when.day)} ${two(when.hour)}${two(when.minute)}';
  return '$stamp${who.isEmpty ? '' : ' $who'}.txt';
}

/// Notepad-friendly bytes: UTF-8 with Windows line endings, like quote follow-up notes.
List<int> noteBytes(String text) => utf8.encode(text.replaceAll('\r\n', '\n').replaceAll('\n', '\r\n'));

String noteText(List<int> bytes) {
  var text = utf8.decode(bytes, allowMalformed: true);
  if (text.startsWith('\uFEFF')) {
    text = text.substring(1);
  }
  return text.replaceAll('\r\n', '\n').replaceAll('\r', '\n');
}

class ClientsApi implements ClientsService {
  ClientsApi(this.client);

  final ApiClient client;
  final _folders = <String, String>{};

  @override
  Future<List<ClientSummary>> clients() async {
    final data = await client.get('/v1/customers', query: {'active_only': 'true'});
    final list = data is Map ? data['customers'] : null;
    if (list is! List) {
      throw const ApiException('The server returned an invalid contact list.');
    }
    return [for (final item in list) if (item is Map) ClientSummary.fromJson(item)]
      ..sort((a, b) => a.name.toLowerCase().compareTo(b.name.toLowerCase()));
  }

  @override
  Future<ClientSummary> createContact(NewContact contact) async {
    final data = await client.post('/v1/customers', contact.toJson());
    if (data is! Map || data['entity_id'] is! String) {
      throw const ApiException('The server returned an invalid contact.');
    }
    return ClientSummary(id: data['entity_id'] as String, name: _text(data, 'name'), code: _text(data, 'customer_code'), city: _text(data, 'city'));
  }

  Future<String?> _folder(ClientSummary summary, {required bool make}) async {
    final known = _folders[summary.id];
    if (known != null) {
      return known;
    }
    final Object? data;
    if (make) {
      data = await client.post('/v1/files/record-folder', {'record_type': 'customer', 'record_id': summary.id});
    } else {
      data = await client.get('/v1/files/record-folder', query: {'record_type': 'customer', 'record_id': summary.id});
    }
    final path = data is Map && data['path'] is String ? data['path'] as String : null;
    if (path != null) {
      _folders[summary.id] = path;
    }
    return path;
  }

  @override
  Future<List<NoteFile>> notes(ClientSummary summary) async {
    final folder = await _folder(summary, make: false);
    if (folder == null) {
      return const [];
    }
    final Object? data;
    try {
      data = await client.get('/v1/files/list', query: {'path': '$folder/$notesFolder'});
    } on ApiException catch (error) {
      if (error.status == 404) {
        return const [];
      }
      rethrow;
    }
    final entries = data is Map ? data['entries'] : null;
    final path = data is Map ? _text(data, 'path') : '';
    if (entries is! List) {
      throw const ApiException('The server returned an invalid folder.');
    }
    return [
      for (final entry in entries)
        if (entry is Map && entry['kind'] == 'file' && _text(entry, 'name').toLowerCase().endsWith('.txt'))
          NoteFile('$path/${_text(entry, 'name')}'),
    ]..sort((a, b) => b.name.compareTo(a.name));
  }

  @override
  Future<(String, SavedNote)> readNote(NoteFile note) async {
    final bytes = await client.download(note.path);
    return (noteText(bytes), SavedNote(note.path, sha256.convert(bytes).toString()));
  }

  @override
  Future<SavedNote> addNote(ClientSummary summary, String author, DateTime when, String text) async {
    final folder = await _folder(summary, make: true);
    if (folder == null) {
      throw const ApiException("The server didn't make a folder for this client.");
    }
    final (path, version) = await client.addFile('$folder/$notesFolder/${noteName(when, author)}', noteBytes(text));
    return SavedNote(path, version);
  }

  @override
  Future<SavedNote> replaceNote(SavedNote note, String text) async {
    final (path, version) = await client.replaceFile(note.path, noteBytes(text), note.version);
    return SavedNote(path, version);
  }
}
