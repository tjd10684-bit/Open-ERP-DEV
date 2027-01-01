import 'package:material_ui/material_ui.dart';

import 'src/server_profile.dart';
import 'src/screens/connect_screen.dart';
import 'src/screens/sign_in_screen.dart';

void main() {
  runApp(OpenErpApp(store: ServerProfileStore()));
}

class OpenErpApp extends StatelessWidget {
  const OpenErpApp({super.key, required this.store});

  final ServerProfileStore store;

  @override
  Widget build(BuildContext context) {
    const seed = Color(0xFF2B6CB0);
    return MaterialApp(
      title: 'Open ERP',
      theme: ThemeData(colorScheme: ColorScheme.fromSeed(seedColor: seed)),
      darkTheme: ThemeData(colorScheme: ColorScheme.fromSeed(seedColor: seed, brightness: Brightness.dark)),
      home: StartScreen(store: store),
    );
  }
}

/// Opens sign-in for the saved server, or asks for a connection code when there is none.
class StartScreen extends StatefulWidget {
  const StartScreen({super.key, required this.store});

  final ServerProfileStore store;

  @override
  State<StartScreen> createState() => _StartScreenState();
}

class _StartScreenState extends State<StartScreen> {
  late final Future<ServerProfile?> _profile = widget.store.load();

  @override
  Widget build(BuildContext context) {
    return FutureBuilder<ServerProfile?>(
      future: _profile,
      builder: (context, snapshot) {
        if (snapshot.connectionState != ConnectionState.done) {
          return const Scaffold(body: Center(child: CircularProgressIndicator()));
        }
        final profile = snapshot.data;
        return profile == null
            ? ConnectScreen(store: widget.store)
            : SignInScreen(store: widget.store, profile: profile);
      },
    );
  }
}
