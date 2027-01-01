import 'package:material_ui/material_ui.dart';

import '../api/api_client.dart';
import '../server_profile.dart';
import 'connect_screen.dart';
import 'home_screen.dart';

/// Sign in to the saved shop server with the username and password from the administrator.
class SignInScreen extends StatefulWidget {
  const SignInScreen({super.key, required this.store, required this.profile, this.message = ''});

  final ServerProfileStore store;
  final ServerProfile profile;

  /// Shown above the form, such as why the last session ended.
  final String message;

  @override
  State<SignInScreen> createState() => _SignInScreenState();
}

class _SignInScreenState extends State<SignInScreen> {
  late final _username = TextEditingController(text: widget.profile.username);
  final _password = TextEditingController();
  late String _error = widget.message;
  bool _busy = false;

  @override
  void dispose() {
    _username.dispose();
    _password.dispose();
    super.dispose();
  }

  Future<void> _signIn() async {
    final username = _username.text.trim();
    if (_busy || username.isEmpty || _password.text.isEmpty) {
      setState(() => _error = 'Enter your username and password.');
      return;
    }
    setState(() {
      _busy = true;
      _error = '';
    });
    final client = ApiClient(widget.profile.server, widget.profile.authority);
    try {
      final account = await client.signIn(username, _password.text);
      await widget.store.save(widget.profile.withUsername(username));
      if (!mounted) {
        client.close();
        return;
      }
      _password.clear();
      await Navigator.of(context).pushReplacement(MaterialPageRoute(
        builder: (_) => HomeScreen(store: widget.store, profile: widget.profile, client: client, account: account),
      ));
    } on ApiException catch (error) {
      client.close();
      if (mounted) {
        setState(() => _error = error.status == null
            ? '${error.message} Outside the shop, check that Tailscale is running on this phone; in the shop, '
                "check that the phone is on the shop's Wi-Fi."
            : error.message);
      }
    } finally {
      if (mounted) {
        setState(() => _busy = false);
      }
    }
  }

  Future<void> _changeServer() async {
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (context) => AlertDialog(
        title: const Text('Use a Different Server?'),
        content: Text('This phone will forget ${widget.profile.server}. You will need a connection code to add it again.'),
        actions: [
          TextButton(onPressed: () => Navigator.pop(context, false), child: const Text('Cancel')),
          TextButton(onPressed: () => Navigator.pop(context, true), child: const Text('Forget Server')),
        ],
      ),
    );
    if (confirmed != true || !mounted) {
      return;
    }
    await widget.store.forget();
    if (!mounted) {
      return;
    }
    await Navigator.of(context).pushReplacement(MaterialPageRoute(builder: (_) => ConnectScreen(store: widget.store)));
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return Scaffold(
      appBar: AppBar(title: const Text('Sign In')),
      body: AutofillGroup(
        child: ListView(
          padding: const EdgeInsets.all(20),
          children: [
            Text('Shop server: ${widget.profile.server}', style: theme.textTheme.bodySmall),
            const SizedBox(height: 20),
            TextField(
              controller: _username,
              enabled: !_busy,
              autocorrect: false,
              textInputAction: TextInputAction.next,
              autofillHints: const [AutofillHints.username],
              decoration: const InputDecoration(labelText: 'Username'),
            ),
            const SizedBox(height: 12),
            TextField(
              controller: _password,
              enabled: !_busy,
              obscureText: true,
              autocorrect: false,
              enableSuggestions: false,
              textInputAction: TextInputAction.done,
              autofillHints: const [AutofillHints.password],
              decoration: const InputDecoration(labelText: 'Password'),
              onSubmitted: (_) => _signIn(),
            ),
            if (_error.isNotEmpty) ...[
              const SizedBox(height: 12),
              Text(_error, style: TextStyle(color: theme.colorScheme.error)),
            ],
            const SizedBox(height: 20),
            FilledButton(
              onPressed: _busy ? null : _signIn,
              style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(56)),
              child: _busy
                  ? const SizedBox.square(dimension: 24, child: CircularProgressIndicator(strokeWidth: 3))
                  : const Text('Sign In'),
            ),
            const SizedBox(height: 32),
            TextButton(onPressed: _busy ? null : _changeServer, child: const Text('Use a Different Server')),
          ],
        ),
      ),
    );
  }
}
