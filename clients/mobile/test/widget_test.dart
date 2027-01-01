import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:open_erp_mobile/main.dart';
import 'package:open_erp_mobile/src/api/api_client.dart';
import 'package:open_erp_mobile/src/api/connection_code.dart';
import 'package:open_erp_mobile/src/screens/connect_screen.dart';
import 'package:open_erp_mobile/src/screens/home_screen.dart';
import 'package:open_erp_mobile/src/server_profile.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'support/certificates.dart';

const profileKey = 'open_erp.server_profile.v1';
final code = 'open-erp://192.168.1.50:8443?ca-sha256=${'ab' * 32}';

void main() {
  setUp(() => SharedPreferences.setMockInitialValues({}));

  testWidgets('a new phone asks for a connection code and explains a wrong one', (tester) async {
    await tester.pumpWidget(OpenErpApp(store: ServerProfileStore()));
    await tester.pumpAndSettle();
    expect(find.text('Connect to Your Shop'), findsOneWidget);
    await tester.enterText(find.byType(TextField), 'https://192.168.1.50:8443');
    await tester.tap(find.text('Check Code'));
    await tester.pump();
    expect(find.text(notACode), findsOneWidget);
  });

  testWidgets('a damaged saved server asks for a connection code again', (tester) async {
    SharedPreferences.setMockInitialValues({profileKey: jsonEncode({'server': 'https://10.0.0.7', 'authority': 'x'})});
    await tester.pumpWidget(OpenErpApp(store: ServerProfileStore()));
    await tester.pumpAndSettle();
    expect(find.text('Connect to Your Shop'), findsOneWidget);
  });

  testWidgets('only a code the server passes is saved, then sign-in opens', (tester) async {
    final checked = <ConnectionCode>[];
    await tester.pumpWidget(MaterialApp(
      home: ConnectScreen(
        store: ServerProfileStore(),
        checkCode: (code) async {
          checked.add(code);
          if (checked.length == 1) {
            throw const ConnectionCheckFailed('certificate', mismatch);
          }
          return 'checked authority';
        },
      ),
    ));
    await tester.enterText(find.byType(TextField), code);
    await tester.tap(find.text('Check Code'));
    await tester.pumpAndSettle();
    expect(find.text(mismatch), findsOneWidget);
    expect((await SharedPreferences.getInstance()).getString(profileKey), isNull);

    await tester.tap(find.text('Check Code'));
    await tester.pumpAndSettle();
    expect(checked.map((code) => code.server), ['https://192.168.1.50:8443', 'https://192.168.1.50:8443']);
    expect(find.text('Shop server: https://192.168.1.50:8443'), findsOneWidget);
    expect(jsonDecode((await SharedPreferences.getInstance()).getString(profileKey)!),
        {'server': 'https://192.168.1.50:8443', 'authority': 'checked authority', 'username': ''});
  });

  final certificates = makeCertificates();
  testWidgets('the home screen offers only what the role allows', skip: certificates == null, (tester) async {
    final authority = certificates!.shopAuthority;
    const shopFloor = Account(
      id: 'account-1', username: 'saw', employeeName: 'Sam Saw', isAdmin: false, roles: ['Shop Floor'],
      modules: {'master_schedule', 'job_traveler'}, permissions: {},
    );
    final client = ApiClient('https://192.168.1.50:8443', authority);
    addTearDown(client.close);
    await tester.pumpWidget(MaterialApp(
      home: HomeScreen(
        store: ServerProfileStore(),
        profile: ServerProfile(server: client.server, authority: authority),
        client: client,
        account: shopFloor,
      ),
    ));
    expect(find.text('Signed in as Sam Saw'), findsOneWidget);
    expect(find.textContaining("Your role doesn't include this."), findsNWidgets(2));
    expect(find.textContaining('Coming in the next update.'), findsNothing);
    for (final title in ['Material at the Saw', 'Shop Board']) {
      expect(tester.widget<ListTile>(find.widgetWithText(ListTile, title)).enabled, isTrue);
    }
  });
}
