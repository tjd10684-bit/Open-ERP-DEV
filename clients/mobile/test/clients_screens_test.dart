import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:open_erp_mobile/src/api/api_client.dart';
import 'package:open_erp_mobile/src/api/clients_api.dart';
import 'package:open_erp_mobile/src/screens/contact_screen.dart';
import 'package:open_erp_mobile/src/screens/notes_screen.dart';

const acme = ClientSummary(id: 'c-1', name: 'Acme Tool', code: 'ACME', city: 'Dayton');
const bolt = ClientSummary(id: 'c-2', name: 'Bolt Works', code: 'BOLT', city: '');

class FakeClients implements ClientsService {
  final list = [acme, bolt];
  final created = <NewContact>[];
  final added = <String>[];
  final replaced = <String>[];
  ApiException? replaceError;
  ApiException? addError;

  @override
  Future<List<ClientSummary>> clients() async => list;

  @override
  Future<ClientSummary> createContact(NewContact contact) async {
    created.add(contact);
    return ClientSummary(id: 'c-new', name: contact.name, code: contact.code, city: contact.city);
  }

  @override
  Future<List<NoteFile>> notes(ClientSummary client) async => const [NoteFile('F/NOTES/2026-12-01 1000 Sam.txt')];

  @override
  Future<(String, SavedNote)> readNote(NoteFile note) async => ('Called about pricing', SavedNote(note.path, 'v1'));

  @override
  Future<SavedNote> addNote(ClientSummary client, String author, DateTime when, String text) async {
    if (addError != null) {
      throw addError!;
    }
    added.add(text);
    return SavedNote('F/NOTES/${noteName(when, author)}', 'v${added.length}');
  }

  @override
  Future<SavedNote> replaceNote(SavedNote note, String text) async {
    final error = replaceError;
    if (error != null) {
      replaceError = null;
      throw error;
    }
    replaced.add(text);
    return SavedNote(note.path, '${note.version}+');
  }
}

Future<void> show(WidgetTester tester, Widget screen) async {
  tester.view
    ..physicalSize = const Size(1236, 4800)
    ..devicePixelRatio = 3;
  addTearDown(tester.view.reset);
  await tester.pumpWidget(MaterialApp(home: screen));
  await tester.pumpAndSettle();
}

Future<void> typeInto(WidgetTester tester, String label, String text) async {
  await tester.enterText(find.widgetWithText(TextField, label), text);
  await tester.pump();
}

NoteEditorScreen editor(FakeClients clients, {String text = '', SavedNote? saved}) => NoteEditorScreen(
      clients: clients,
      client: acme,
      author: 'Sam',
      onSessionEnded: () {},
      text: text,
      saved: saved,
      now: () => DateTime(2027, 1, 1, 9, 30),
      autosaveDelay: const Duration(seconds: 4),
    );

void main() {
  testWidgets('a new contact needs a name, warns about a likely duplicate, then offers notes', (tester) async {
    final clients = FakeClients();
    final opened = <ClientSummary>[];
    await show(tester, NewContactScreen(clients: clients, onSessionEnded: () {}, openNotes: opened.add));
    await tester.tap(find.text('Save Contact'));
    await tester.pump();
    expect(find.text('Enter a Name before saving.'), findsOneWidget);

    await typeInto(tester, 'Name *', 'acme tool');
    await typeInto(tester, 'Contact Code', 'ACM2');
    await tester.tap(find.text('Save Contact'));
    await tester.pumpAndSettle();
    expect(find.text('Acme Tool (ACME) is already saved. Save another contact anyway?'), findsOneWidget);
    await tester.tap(find.text('Save Anyway'));
    await tester.pumpAndSettle();
    expect(clients.created.single.name, 'acme tool');
    expect(find.text('Saved acme tool.'), findsOneWidget);
    await tester.tap(find.text('Take Notes'));
    expect(opened.single.id, 'c-new');
  });

  testWidgets("a contact saved without a code can't keep notes yet", (tester) async {
    final clients = FakeClients();
    await show(tester, NewContactScreen(clients: clients, onSessionEnded: () {}, openNotes: (_) {}));
    await typeInto(tester, 'Name *', 'New Prospect');
    await tester.tap(find.text('Save Contact'));
    await tester.pumpAndSettle();
    expect(find.textContaining('Notes need a Contact Code.'), findsOneWidget);
    expect(tester.widget<FilledButton>(find.widgetWithText(FilledButton, 'Take Notes')).onPressed, isNull);
  });

  testWidgets('find a client, then see their notes', (tester) async {
    await show(tester, ClientPickerScreen(clients: FakeClients(), author: 'Sam', onSessionEnded: () {}));
    await tester.enterText(find.byType(TextField), 'bol');
    await tester.pump();
    expect(find.text('Acme Tool'), findsNothing);
    expect(find.text('Bolt Works'), findsOneWidget);
    await tester.tap(find.text('Bolt Works'));
    await tester.pumpAndSettle();
    expect(find.text('2026-12-01 1000 Sam'), findsOneWidget);
    expect(find.text('New Note'), findsOneWidget);
  });

  testWidgets('a new note saves after a pause, then each change replaces it', (tester) async {
    final clients = FakeClients();
    await show(tester, editor(clients));
    await tester.enterText(find.byType(TextField), 'Wants 50 pcs');
    await tester.pump(const Duration(seconds: 3));
    expect(clients.added, isEmpty, reason: 'Still typing.');
    await tester.pump(const Duration(seconds: 2));
    expect(clients.added, ['Wants 50 pcs']);
    expect(find.text('Saved 09:30.'), findsOneWidget);

    await tester.enterText(find.byType(TextField), 'Wants 50 pcs by March');
    await tester.tap(find.text('Save'));
    await tester.pumpAndSettle();
    expect(clients.replaced, ['Wants 50 pcs by March']);
    expect(clients.added, hasLength(1));
  });

  testWidgets("a note someone else changed is kept as a new note instead of overwriting theirs", (tester) async {
    final clients = FakeClients()..replaceError = const ApiException('The file changed.', status: 412);
    await show(tester, editor(clients, text: 'Called about pricing', saved: const SavedNote('F/NOTES/a.txt', 'v1')));
    await tester.enterText(find.byType(TextField), 'Called about pricing. Sending a quote.');
    await tester.tap(find.text('Save'));
    await tester.pumpAndSettle();
    expect(clients.replaced, isEmpty);
    expect(clients.added, ['Called about pricing. Sending a quote.']);
    expect(find.textContaining('yours was saved as a new note'), findsOneWidget);
  });

  testWidgets('leaving saves first; a blank new note saves nothing; a failed save asks before leaving', (tester) async {
    final clients = FakeClients();
    await show(tester, Builder(builder: (context) => TextButton(
          onPressed: () => Navigator.of(context).push(MaterialPageRoute(builder: (_) => editor(clients))),
          child: const Text('Open'),
        )));
    await tester.tap(find.text('Open'));
    await tester.pumpAndSettle();
    await tester.pageBack();
    await tester.pumpAndSettle();
    expect(find.text('Open'), findsOneWidget);
    expect(clients.added, isEmpty);

    await tester.tap(find.text('Open'));
    await tester.pumpAndSettle();
    await tester.enterText(find.byType(TextField), 'Follow up Friday');
    await tester.pump();
    await tester.pageBack();
    await tester.pumpAndSettle();
    expect(clients.added, ['Follow up Friday']);
    expect(find.text('Open'), findsOneWidget);

    clients.addError = const ApiException("Can't reach the server.");
    await tester.tap(find.text('Open'));
    await tester.pumpAndSettle();
    await tester.enterText(find.byType(TextField), 'Unsent');
    await tester.pump();
    await tester.pageBack();
    await tester.pumpAndSettle();
    expect(find.text('Note Not Saved'), findsOneWidget);
    await tester.tap(find.text('Stay'));
    await tester.pumpAndSettle();
    expect(find.textContaining("Not saved: Can't reach the server."), findsOneWidget);
  });
}
