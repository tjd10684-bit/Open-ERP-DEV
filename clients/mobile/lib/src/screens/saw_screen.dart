import 'package:flutter/services.dart';
import 'package:material_ui/material_ui.dart';

import '../api/api_client.dart';
import '../api/saw_api.dart';
import 'scan_screen.dart';

typedef Scanner = Future<String?> Function(BuildContext context, {required String title, required String hint});

enum CountMode { add, total }

const noInspection =
    "This job has no Quality Builder inspection yet, so parts cut can't be saved here. Start it in Quality "
    'Builder; the material link still saves.';

/// Scan a traveler and a material tag to link them, and add to the job's Parts Cut count.
class SawScreen extends StatefulWidget {
  const SawScreen({super.key, required this.saw, required this.onSessionEnded, this.scan = ScanScreen.scan});

  final SawService saw;
  final VoidCallback onSessionEnded;
  final Scanner scan;

  @override
  State<SawScreen> createState() => _SawScreenState();
}

class _SawScreenState extends State<SawScreen> {
  final _amount = TextEditingController();
  TravelerInfo? _traveler;
  MaterialInfo? _material;
  HandCounts? _counts;
  String _countsNote = '';
  CountMode _mode = CountMode.add;
  String _message = '';
  bool _failed = false;
  bool _busy = false;

  @override
  void dispose() {
    _amount.dispose();
    super.dispose();
  }

  bool get _tagConflict =>
      _material != null && _traveler?.link != null && _traveler!.link!.certificateId != _material!.certificateId;
  bool get _willAttach => _material != null && _traveler?.link == null;
  int? get _entered => int.tryParse(_amount.text);

  int? get _newTotal {
    final entered = _entered;
    final counts = _counts;
    if (entered == null || counts == null) {
      return null;
    }
    return _mode == CountMode.add ? (entered > 0 ? (counts.partsCut ?? 0) + entered : null) : entered;
  }

  bool get _willCount => _newTotal != null && _newTotal != _counts?.partsCut;
  bool get _canSave => !_busy && _traveler != null && !_tagConflict && (_willAttach || _willCount);

  void _show(String message, {bool failed = false}) => setState(() {
        _message = message;
        _failed = failed;
      });

  /// Runs a server call; returns false after showing why it failed.
  Future<bool> _call(Future<void> Function() action) async {
    setState(() => _busy = true);
    try {
      await action();
      return true;
    } on ApiException catch (error) {
      if (error.status == 401) {
        widget.onSessionEnded();
      } else if (mounted) {
        _show(error.message, failed: true);
      }
      return false;
    } finally {
      if (mounted) {
        setState(() => _busy = false);
      }
    }
  }

  Future<void> _scanTraveler() async {
    final scan = await widget.scan(context, title: 'Scan Traveler', hint: "Point the camera at the traveler's QR code.");
    if (scan == null || !mounted) {
      return;
    }
    setState(() {
      _traveler = null;
      _material = null;
      _counts = null;
      _countsNote = '';
      _amount.clear();
      _message = '';
    });
    await _call(() async {
      final traveler = await widget.saw.lookupTraveler(scan);
      setState(() => _traveler = traveler);
      await _loadCounts(traveler);
    });
  }

  Future<void> _loadCounts(TravelerInfo traveler) async {
    try {
      final counts = await widget.saw.counts(traveler);
      setState(() {
        _counts = counts;
        _countsNote = counts == null ? noInspection : '';
      });
    } on ApiException catch (error) {
      if (error.status == 401) {
        rethrow;
      }
      setState(() {
        _counts = null;
        _countsNote = error.status == 403 ? "Your role doesn't include recording parts cut." : error.message;
      });
    }
  }

  Future<void> _scanMaterial() async {
    final scan = await widget.scan(context, title: 'Scan Material Tag', hint: "Point the camera at the material tag's QR code.");
    if (scan == null || !mounted) {
      return;
    }
    setState(() {
      _material = null;
      _message = '';
    });
    await _call(() async {
      final material = await widget.saw.lookupMaterial(scan);
      setState(() => _material = material);
    });
  }

  Future<void> _save() async {
    final traveler = _traveler!;
    final saved = <String>[];
    final ok = await _call(() async {
      if (_willAttach) {
        final link = await widget.saw.attach(traveler, _material!);
        setState(() => _traveler = traveler.withLink(link));
        saved.add('material ${link.certNumber} linked');
      }
      if (_willCount) {
        final total = _newTotal!;
        try {
          final counts = await widget.saw.saveCounts(traveler, _counts!, total);
          setState(() {
            _counts = counts;
            _amount.clear();
          });
          saved.add('parts cut now $total');
        } on ApiException catch (error) {
          if (error.kind != 'changed') {
            rethrow;
          }
          await _loadCounts(traveler);
          throw ApiException(
            "Someone else changed this job's count; it's now ${_counts?.partsCut ?? 0}. Check the number and "
            'save again.',
            status: error.status,
          );
        }
      }
    });
    if (!mounted) {
      return;
    }
    if (ok) {
      _show('Saved: ${saved.join('; ')}.');
    } else if (saved.isNotEmpty) {
      _show('Saved: ${saved.join('; ')}. $_message', failed: true);
    }
  }

  void _nextJob() => setState(() {
        _traveler = null;
        _material = null;
        _counts = null;
        _countsNote = '';
        _amount.clear();
        _message = '';
      });

  @override
  Widget build(BuildContext context) {
    final traveler = _traveler;
    return Scaffold(
      appBar: AppBar(
        title: const Text('Material at the Saw'),
        actions: [if (traveler != null) TextButton(onPressed: _busy ? null : _nextJob, child: const Text('Next Job'))],
      ),
      body: ListView(
        padding: const EdgeInsets.all(12),
        children: [
          _travelerCard(traveler),
          if (traveler != null) _materialCard(traveler),
          if (traveler != null) _countsCard(traveler),
          if (traveler != null)
            Padding(
              padding: const EdgeInsets.symmetric(vertical: 12),
              child: FilledButton(
                onPressed: _canSave ? _save : null,
                style: FilledButton.styleFrom(minimumSize: const Size.fromHeight(56)),
                child: const Text('Save'),
              ),
            ),
          if (_busy) const Center(child: Padding(padding: EdgeInsets.all(8), child: CircularProgressIndicator())),
          if (_message.isNotEmpty)
            Text(
              _message,
              style: TextStyle(
                color: _failed ? Theme.of(context).colorScheme.error : Colors.green.shade700,
                fontSize: 16,
              ),
            ),
        ],
      ),
    );
  }

  Widget _travelerCard(TravelerInfo? traveler) {
    return _Section(
      title: 'Traveler',
      children: [
        if (traveler != null) ...[
          Text(
            'Part ${traveler.partNumber}${traveler.revision.isEmpty ? '' : ' Rev ${traveler.revision}'}',
            style: Theme.of(context).textTheme.titleLarge,
          ),
          Text([if (traveler.poNumber.isNotEmpty) 'PO ${traveler.poNumber}', traveler.customer].join(' · ')),
          Text(['Quantity ${traveler.quantity}', if (traveler.dueDate.isNotEmpty) 'Due ${traveler.dueDate}'].join(' · ')),
          const SizedBox(height: 8),
        ],
        _ScanButton(
          label: traveler == null ? 'Scan Traveler' : 'Scan a Different Traveler',
          primary: traveler == null,
          onPressed: _busy ? null : _scanTraveler,
        ),
      ],
    );
  }

  Widget _materialCard(TravelerInfo traveler) {
    final colors = Theme.of(context).colorScheme;
    final material = _material;
    final link = traveler.link;
    String status;
    Color? color;
    if (material == null) {
      status = link == null ? 'No material linked yet.' : 'Linked: ${_describe(link.certNumber, link.heatNumber)}'
          '${link.attachedBy.isEmpty ? '' : ' by ${link.attachedBy}'}.';
    } else if (_tagConflict) {
      status = 'This job already has material ${_describe(link!.certNumber, link.heatNumber)}. A job holds one tag; '
          'ask the office to correct it.';
      color = colors.error;
    } else if (link != null) {
      status = 'Already linked to this job.';
      color = Colors.green.shade700;
    } else {
      status = 'Will be linked when you save.';
    }
    return _Section(
      title: 'Material Tag',
      children: [
        if (material != null) ...[
          Text(_describe(material.certNumber, material.heatNumber), style: Theme.of(context).textTheme.titleMedium),
          if (material.material.isNotEmpty) Text(material.material),
          if (material.supplier.isNotEmpty) Text(material.supplier),
          const SizedBox(height: 4),
        ],
        Text(status, style: TextStyle(color: color)),
        const SizedBox(height: 8),
        _ScanButton(
          label: material == null ? 'Scan Material Tag' : 'Scan a Different Tag',
          primary: material == null && link == null,
          onPressed: _busy ? null : _scanMaterial,
        ),
      ],
    );
  }

  Widget _countsCard(TravelerInfo traveler) {
    final counts = _counts;
    if (counts == null) {
      return _Section(title: 'Parts Cut', children: [Text(_countsNote.isEmpty ? 'Checking...' : _countsNote)]);
    }
    final total = _newTotal;
    return _Section(
      title: 'Parts Cut',
      children: [
        Text('So far: ${counts.partsCut ?? 0} of ${traveler.quantity}', style: Theme.of(context).textTheme.titleMedium),
        const SizedBox(height: 8),
        SegmentedButton<CountMode>(
          segments: const [
            ButtonSegment(value: CountMode.add, label: Text('Add Parts Cut')),
            ButtonSegment(value: CountMode.total, label: Text('Fix the Total')),
          ],
          selected: {_mode},
          onSelectionChanged: (selection) => setState(() => _mode = selection.single),
        ),
        const SizedBox(height: 8),
        TextField(
          controller: _amount,
          enabled: !_busy,
          keyboardType: TextInputType.number,
          inputFormatters: [FilteringTextInputFormatter.digitsOnly, LengthLimitingTextInputFormatter(6)],
          decoration: InputDecoration(labelText: _mode == CountMode.add ? 'Parts just cut' : 'Correct total'),
          onChanged: (_) => setState(() {}),
        ),
        if (total != null) ...[
          const SizedBox(height: 8),
          Text('New total: $total', style: Theme.of(context).textTheme.titleMedium),
        ],
      ],
    );
  }
}

String _describe(String certNumber, String heatNumber) =>
    [if (certNumber.isNotEmpty) 'Cert $certNumber', if (heatNumber.isNotEmpty) 'Heat $heatNumber'].join(' · ');

class _Section extends StatelessWidget {
  const _Section({required this.title, required this.children});

  final String title;
  final List<Widget> children;

  @override
  Widget build(BuildContext context) => Card(
        child: Padding(
          padding: const EdgeInsets.all(16),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Text(title, style: Theme.of(context).textTheme.labelLarge),
              const SizedBox(height: 8),
              ...children,
            ],
          ),
        ),
      );
}

class _ScanButton extends StatelessWidget {
  const _ScanButton({required this.label, required this.primary, required this.onPressed});

  final String label;
  final bool primary;
  final VoidCallback? onPressed;

  @override
  Widget build(BuildContext context) {
    const size = Size.fromHeight(52);
    final icon = const Icon(Icons.qr_code_scanner);
    return primary
        ? FilledButton.icon(onPressed: onPressed, icon: icon, label: Text(label), style: FilledButton.styleFrom(minimumSize: size))
        : OutlinedButton.icon(onPressed: onPressed, icon: icon, label: Text(label), style: OutlinedButton.styleFrom(minimumSize: size));
  }
}
