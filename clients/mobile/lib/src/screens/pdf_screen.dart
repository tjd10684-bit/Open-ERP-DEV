import 'dart:typed_data';

import 'package:material_ui/material_ui.dart';
import 'package:pdfx/pdfx.dart';

/// A traveler or drawing, kept in memory only and shown inside the app with pinch-zoom.
class PdfScreen extends StatefulWidget {
  const PdfScreen({super.key, required this.name, required this.data});

  final String name;
  final Uint8List data;

  @override
  State<PdfScreen> createState() => _PdfScreenState();
}

class _PdfScreenState extends State<PdfScreen> {
  late final _controller = PdfControllerPinch(document: PdfDocument.openData(widget.data));

  @override
  void dispose() {
    _controller.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(title: Text(widget.name, overflow: TextOverflow.ellipsis)),
      body: PdfViewPinch(controller: _controller),
    );
  }
}
