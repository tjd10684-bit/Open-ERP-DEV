import 'package:material_ui/material_ui.dart';

import '../api/api_client.dart';
import '../api/connection_code.dart';
import '../server_profile.dart';
import 'scan_screen.dart';
import 'sign_in_screen.dart';

const steps = ['Read the code', 'Reach the server', 'Check the certificate against the code', 'Save it on this phone'];

enum CheckState { waiting, working, done, failed }

/// Scan or paste the administrator's connection code, check the server against it, then save it.
class ConnectScreen extends StatefulWidget {
  const ConnectScreen({super.key, required this.store, this.checkCode = fetchAuthority});

  final ServerProfileStore store;
  final Future<String> Function(ConnectionCode code) checkCode;

  @override
  State<ConnectScreen> createState() => _ConnectScreenState();
}

class _ConnectScreenState extends State<ConnectScreen> {
  final _code = TextEditingController();
  List<CheckState> _states = const [];
  String _message = '';
  bool _warning = false;
  bool _busy = false;

  @override
  void dispose() {
    _code.dispose();
    super.dispose();
  }

  void _show(List<CheckState> states, String message, {bool warning = false}) {
    setState(() {
      _states = states;
      _message = message;
      _warning = warning;
    });
  }

  Future<void> _scan() async {
    final text = await ScanScreen.scan(
      context,
      title: 'Scan Connection Code',
      hint: 'Point the camera at the connection code QR your administrator showed you.',
    );
    if (text == null || !mounted) {
      return;
    }
    _code.text = text;
    await _check();
  }

  Future<void> _check() async {
    if (_busy) {
      return;
    }
    final ConnectionCode code;
    try {
      code = parseConnectionCode(_code.text);
    } on FormatException catch (error) {
      _show(const [CheckState.failed], error.message, warning: true);
      return;
    }
    _show(const [CheckState.done, CheckState.working], 'Checking ${code.server}...');
    setState(() => _busy = true);
    try {
      final authority = await widget.checkCode(code);
      if (!mounted) {
        return;
      }
      final profile = ServerProfile(server: code.server, authority: authority);
      await widget.store.save(profile);
      if (!mounted) {
        return;
      }
      _show(const [CheckState.done, CheckState.done, CheckState.done, CheckState.done],
          'This phone now recognizes ${code.server}.');
      await Navigator.of(context).pushReplacement(
        MaterialPageRoute(builder: (_) => SignInScreen(store: widget.store, profile: profile)),
      );
    } on ConnectionCheckFailed catch (error) {
      _show(
        error.step == 'certificate'
            ? const [CheckState.done, CheckState.done, CheckState.failed]
            : const [CheckState.done, CheckState.failed],
        error.message,
        warning: true,
      );
    } on Exception catch (error) {
      _show(const [CheckState.done, CheckState.done, CheckState.done, CheckState.failed], '$error', warning: true);
    } finally {
      if (mounted) {
        setState(() => _busy = false);
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return Scaffold(
      appBar: AppBar(title: const Text('Connect to Your Shop')),
      body: ListView(
        padding: const EdgeInsets.all(20),
        children: [
          const Text(
            'Scan the connection code your administrator shows you, or paste the code they sent. It tells the app '
            "where the shop server is and how to recognize it; it isn't a password. Outside the shop, start "
            'Tailscale first.',
          ),
          const SizedBox(height: 20),
          FilledButton.icon(
            onPressed: _busy ? null : _scan,
            icon: const Icon(Icons.qr_code_scanner),
            label: const Text('Scan Connection Code'),
            style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(56)),
          ),
          const SizedBox(height: 20),
          TextField(
            controller: _code,
            enabled: !_busy,
            minLines: 1,
            maxLines: 4,
            decoration: const InputDecoration(labelText: 'Or paste the code', hintText: 'open-erp://...'),
            onChanged: (_) => _show(const [], ''),
          ),
          const SizedBox(height: 12),
          OutlinedButton(
            onPressed: _busy ? null : _check,
            style: OutlinedButton.styleFrom(minimumSize: const Size.fromHeight(48)),
            child: const Text('Check Code'),
          ),
          const SizedBox(height: 20),
          for (var index = 0; index < steps.length; index++)
            _StepRow(label: steps[index], state: index < _states.length ? _states[index] : CheckState.waiting),
          if (_message.isNotEmpty) ...[
            const SizedBox(height: 12),
            Text(
              _message,
              style: TextStyle(color: _warning ? theme.colorScheme.error : theme.colorScheme.onSurface),
            ),
          ],
        ],
      ),
    );
  }
}

class _StepRow extends StatelessWidget {
  const _StepRow({required this.label, required this.state});

  final String label;
  final CheckState state;

  @override
  Widget build(BuildContext context) {
    final colors = Theme.of(context).colorScheme;
    final (icon, color) = switch (state) {
      CheckState.waiting => (Icons.radio_button_unchecked, colors.outline),
      CheckState.working => (Icons.play_arrow, colors.primary),
      CheckState.done => (Icons.check_circle, Colors.green),
      CheckState.failed => (Icons.cancel, colors.error),
    };
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 4),
      child: Row(
        children: [
          Icon(icon, color: color, semanticLabel: state.name),
          const SizedBox(width: 12),
          Expanded(child: Text(label)),
        ],
      ),
    );
  }
}
