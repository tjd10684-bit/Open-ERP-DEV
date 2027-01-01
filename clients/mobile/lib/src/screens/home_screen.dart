import 'package:material_ui/material_ui.dart';

import '../api/api_client.dart';
import '../api/board_api.dart';
import '../api/clients_api.dart';
import '../api/saw_api.dart';
import '../server_profile.dart';
import 'board_screen.dart';
import 'contact_screen.dart';
import 'notes_screen.dart';
import 'saw_screen.dart';
import 'sign_in_screen.dart';

enum FeatureId { saw, board, contact, notes }

/// One thing the app does, and the desktop screens (module ids) a role needs for it on the server.
class Feature {
  const Feature(this.id, this.title, this.description, this.icon, {this.screens = const [], this.ready = false});

  final FeatureId id;
  final String title;
  final String description;
  final IconData icon;

  /// Any one of these opens it; empty means every account with a business role.
  final List<String> screens;
  final bool ready;

  bool allowedFor(Account account) => account.hasRole && (screens.isEmpty || account.opensAny(screens));
}

const features = [
  Feature(FeatureId.saw, 'Material at the Saw', 'Scan a traveler and a material tag to link them, and record parts cut.',
      Icons.qr_code_scanner, ready: true),
  Feature(FeatureId.board, 'Shop Board', 'See the board, start and finish operations, open travelers and drawings.',
      Icons.view_kanban_outlined, screens: ['master_schedule'], ready: true),
  Feature(FeatureId.contact, 'New Contact', 'Add a new client and their contact details.', Icons.person_add_alt_1_outlined,
      screens: ['customer_registry', 'quote_builder'], ready: true),
  Feature(FeatureId.notes, 'Client Notes', 'Take notes while you talk with a client.', Icons.edit_note,
      screens: ['customer_registry', 'quote_builder'], ready: true),
];

class HomeScreen extends StatefulWidget {
  const HomeScreen({
    super.key,
    required this.store,
    required this.profile,
    required this.client,
    required this.account,
  });

  final ServerProfileStore store;
  final ServerProfile profile;
  final ApiClient client;
  final Account account;

  @override
  State<HomeScreen> createState() => _HomeScreenState();
}

class _HomeScreenState extends State<HomeScreen> {
  bool _signingOut = false;

  void _toSignIn(String message) {
    widget.client.close();
    Navigator.of(context).pushAndRemoveUntil(
      MaterialPageRoute(
        builder: (_) => SignInScreen(
          store: widget.store,
          profile: widget.profile.withUsername(widget.account.username),
          message: message,
        ),
      ),
      (_) => false,
    );
  }

  Future<void> _signOut() async {
    setState(() => _signingOut = true);
    var message = '';
    try {
      await widget.client.signOut();
    } on ApiException {
      message = "Signed out on this phone. The server couldn't be told; your session there ends on its own.";
    }
    if (mounted) {
      _toSignIn(message);
    }
  }

  void _sessionEnded() {
    if (mounted) {
      _toSignIn('Your sign-in has ended. Sign in again.');
    }
  }

  void _open(Feature feature) {
    final clients = ClientsApi(widget.client);
    final author = widget.account.displayName;
    final Widget screen = switch (feature.id) {
      FeatureId.saw => SawScreen(saw: SawApi(widget.client), onSessionEnded: _sessionEnded),
      FeatureId.board => BoardScreen(board: BoardApi(widget.client), onSessionEnded: _sessionEnded),
      FeatureId.contact => NewContactScreen(
          clients: clients,
          onSessionEnded: _sessionEnded,
          openNotes: (client) => Navigator.of(context).push(MaterialPageRoute(
            builder: (_) => ClientNotesScreen(clients: clients, client: client, author: author, onSessionEnded: _sessionEnded),
          )),
        ),
      FeatureId.notes => ClientPickerScreen(clients: clients, author: author, onSessionEnded: _sessionEnded),
    };
    Navigator.of(context).push(MaterialPageRoute(builder: (_) => screen));
  }

  @override
  Widget build(BuildContext context) {
    final account = widget.account;
    final theme = Theme.of(context);
    return Scaffold(
      appBar: AppBar(
        title: const Text('Open ERP'),
        actions: [
          IconButton(
            tooltip: 'Sign Out',
            icon: const Icon(Icons.logout),
            onPressed: _signingOut ? null : _signOut,
          ),
        ],
      ),
      body: ListView(
        padding: const EdgeInsets.all(16),
        children: [
          Text('Signed in as ${account.displayName}', style: theme.textTheme.titleMedium),
          Text(
            account.roles.isEmpty ? 'No business role on this server yet; ask your administrator.' : account.roles.join(', '),
            style: theme.textTheme.bodySmall,
          ),
          const SizedBox(height: 16),
          for (final feature in features)
            _FeatureCard(feature: feature, allowed: feature.allowedFor(account), onTap: () => _open(feature)),
        ],
      ),
    );
  }
}

class _FeatureCard extends StatelessWidget {
  const _FeatureCard({required this.feature, required this.allowed, required this.onTap});

  final Feature feature;
  final bool allowed;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final note = !allowed
        ? "Your role doesn't include this."
        : feature.ready
            ? ''
            : 'Coming in the next update.';
    return Card(
      child: ListTile(
        enabled: allowed && feature.ready,
        onTap: onTap,
        leading: Icon(feature.icon, size: 32),
        title: Text(feature.title),
        subtitle: Text(note.isEmpty ? feature.description : '${feature.description}\n$note'),
        isThreeLine: note.isNotEmpty,
        minVerticalPadding: 12,
        trailing: allowed && feature.ready ? const Icon(Icons.chevron_right) : null,
      ),
    );
  }
}
