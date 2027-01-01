import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:open_erp_mobile/src/api/api_client.dart';
import 'package:open_erp_mobile/src/api/saw_api.dart';
import 'package:open_erp_mobile/src/screens/saw_screen.dart';

const travelerScan = 'OPEN-ERP:TRAVELER:5b0e8f6e-2d1c-4d0a-9a51-0e5c2b8d4a17';
const tagA = 'OPEN-ERP:CERT:cert-a';
const tagB = 'OPEN-ERP:CERT:cert-b';

CertificateLink linkTo(MaterialInfo material) => CertificateLink(
      certificateId: material.certificateId,
      certNumber: material.certNumber,
      heatNumber: material.heatNumber,
      material: material.material,
      attachedAt: '2027-01-01T08:00:00',
      attachedBy: 'operator',
    );

MaterialInfo materialFor(String scan) => MaterialInfo(
      scan: scan,
      certificateId: scan == tagB ? 'cert-b' : 'cert-a',
      certNumber: scan == tagB ? 'C-200' : 'C-100',
      heatNumber: 'H-7',
      material: '304 SS',
      supplier: 'Supply Co',
      version: 'v1',
    );

class FakeSaw implements SawService {
  FakeSaw({this.link, this.countsNow});

  CertificateLink? link;
  HandCounts? countsNow;
  ApiException? lookupError;
  ApiException? saveError;
  final attached = <String>[];
  final savedTotals = <int>[];

  @override
  Future<TravelerInfo> lookupTraveler(String scan) async {
    if (lookupError != null) {
      throw lookupError!;
    }
    return TravelerInfo(
      scan: scan, jobId: 'job-1', recordId: 'line-1', partNumber: 'SAW-1', revision: 'A', quantity: 50,
      dueDate: '2027-02-01', customer: 'Synthetic', poNumber: 'SAW-PO', link: link,
    );
  }

  @override
  Future<MaterialInfo> lookupMaterial(String scan) async => materialFor(scan);

  @override
  Future<HandCounts?> counts(TravelerInfo traveler) async => countsNow;

  @override
  Future<CertificateLink> attach(TravelerInfo traveler, MaterialInfo material) async {
    attached.add(material.certificateId);
    return link = linkTo(material);
  }

  @override
  Future<HandCounts> saveCounts(TravelerInfo traveler, HandCounts current, int partsCut) async {
    final error = saveError;
    if (error != null) {
      saveError = null;
      throw error;
    }
    savedTotals.add(partsCut);
    return countsNow = HandCounts(path: current.path, sha256: 'v${savedTotals.length}', partsCut: partsCut, finishedPieces: 3);
  }
}

HandCounts counted(int partsCut) => HandCounts(path: 'P/job.xlsx', sha256: 'v0', partsCut: partsCut, finishedPieces: 3);

Future<void> open(WidgetTester tester, FakeSaw saw, List<String> scans, {VoidCallback? onSessionEnded}) async {
  // A phone's width, tall enough that the whole form is on screen.
  tester.view
    ..physicalSize = const Size(1236, 4800)
    ..devicePixelRatio = 3;
  addTearDown(tester.view.reset);
  await tester.pumpWidget(MaterialApp(
    home: SawScreen(
      saw: saw,
      onSessionEnded: onSessionEnded ?? () {},
      scan: (context, {required title, required hint}) async => scans.removeAt(0),
    ),
  ));
}

Future<void> reveal(WidgetTester tester, Finder finder) =>
    tester.scrollUntilVisible(finder, 100, scrollable: find.byType(Scrollable).first);

Future<void> tap(WidgetTester tester, String text) async {
  await reveal(tester, find.text(text));
  await tester.tap(find.text(text));
  await tester.pumpAndSettle();
}

Future<bool> saveEnabled(WidgetTester tester) async {
  final save = find.widgetWithText(FilledButton, 'Save');
  await reveal(tester, save);
  return tester.widget<FilledButton>(save).onPressed != null;
}

void main() {
  testWidgets('scan the traveler and tag, add what was just cut, and save both', (tester) async {
    final saw = FakeSaw(countsNow: counted(20));
    await open(tester, saw, [travelerScan, tagA]);
    await tap(tester, 'Scan Traveler');
    expect(find.text('Part SAW-1 Rev A'), findsOneWidget);
    expect(find.text('So far: 20 of 50'), findsOneWidget);
    expect(await saveEnabled(tester), isFalse);

    await tap(tester, 'Scan Material Tag');
    expect(find.text('Will be linked when you save.'), findsOneWidget);
    await tester.enterText(find.byType(TextField), '5');
    await tester.pump();
    expect(find.text('New total: 25'), findsOneWidget);
    await tap(tester, 'Save');

    expect(saw.attached, ['cert-a']);
    expect(saw.savedTotals, [25]);
    expect(find.text('Saved: material C-100 linked; parts cut now 25.'), findsOneWidget);
    expect(find.text('So far: 25 of 50'), findsOneWidget);
    expect(find.text('Already linked to this job.'), findsOneWidget);
    expect(await saveEnabled(tester), isFalse, reason: 'Nothing new to save.');
  });

  testWidgets('fix the total sets the exact count without a tag when the job is already linked', (tester) async {
    final saw = FakeSaw(link: linkTo(materialFor(tagA)), countsNow: counted(20));
    await open(tester, saw, [travelerScan]);
    await tap(tester, 'Scan Traveler');
    expect(find.text('Linked: Cert C-100 · Heat H-7 by operator.'), findsOneWidget);
    await tap(tester, 'Fix the Total');
    await tester.enterText(find.byType(TextField), '12');
    await tester.pump();
    expect(find.text('New total: 12'), findsOneWidget);
    await tap(tester, 'Save');
    expect(saw.attached, <String>[]);
    expect(saw.savedTotals, [12]);
  });

  testWidgets('a job without an inspection still links its material', (tester) async {
    final saw = FakeSaw();
    await open(tester, saw, [travelerScan, tagA]);
    await tap(tester, 'Scan Traveler');
    expect(find.text(noInspection), findsOneWidget);
    expect(find.byType(TextField), findsNothing);
    await tap(tester, 'Scan Material Tag');
    await tap(tester, 'Save');
    expect(saw.attached, ['cert-a']);
    expect(saw.savedTotals, <int>[]);
    expect(find.text('Saved: material C-100 linked.'), findsOneWidget);
  });

  testWidgets('a second tag is refused before anything is saved', (tester) async {
    final saw = FakeSaw(link: linkTo(materialFor(tagA)), countsNow: counted(20));
    await open(tester, saw, [travelerScan, tagB]);
    await tap(tester, 'Scan Traveler');
    await tap(tester, 'Scan Material Tag');
    expect(find.textContaining('This job already has material Cert C-100 · Heat H-7.'), findsOneWidget);
    await tester.enterText(find.byType(TextField), '5');
    await tester.pump();
    expect(await saveEnabled(tester), isFalse);
  });

  testWidgets("a count someone else changed is read again, not overwritten", (tester) async {
    final saw = FakeSaw(countsNow: counted(20));
    await open(tester, saw, [travelerScan]);
    await tap(tester, 'Scan Traveler');
    await tester.enterText(find.byType(TextField), '5');
    await tester.pump();
    saw
      ..countsNow = counted(30)
      ..saveError = const ApiException('The job changed.', status: 409, kind: 'changed');
    await tap(tester, 'Save');
    expect(saw.savedTotals, isEmpty);
    expect(find.textContaining("Someone else changed this job's count; it's now 30."), findsOneWidget);
    expect(find.text('New total: 35'), findsOneWidget, reason: 'The entry is kept and added to the new total.');
  });

  testWidgets('an ended sign-in goes back to sign-in', (tester) async {
    var ended = 0;
    final saw = FakeSaw()..lookupError = const ApiException('Your sign-in has ended.', status: 401);
    await open(tester, saw, [travelerScan], onSessionEnded: () => ended++);
    await tap(tester, 'Scan Traveler');
    expect(ended, 1);
  });
}
