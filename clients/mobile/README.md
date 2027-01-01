# Open ERP for Android

Open ERP on a phone, for the shop floor and the office. The app talks to the shop's private
Linux server over HTTPS, through the same API as the Windows app (API contract 2, so Linux
server 0.5.3 or later). It has no database of its own: the phone keeps only the server's
address, the shop's certificate authority and your sign-in.

First tester build: **0.1.0**, published with
[Open ERP 0.6.1](https://github.com/tjd10684-bit/Open-ERP-Downloads/releases/tag/v0.6.1).

## What it does

- **Connect by QR code.** On a Windows PC (0.6.1 or later), a setup administrator opens
  **IT & Systems > Server Access**, the **Connection Code** tab, and chooses **Check Connection
  Code**; the QR code appears beside the code. On the phone tap **Scan Connection Code**. The
  app checks the server's certificate against the shop authority named in the code, then you
  sign in with your own Open ERP username and password.
- **Shop Board.** One tab per column, with the same work-center colors as the Windows board,
  a route bar on each card and amber borders for late or review cards. Filter by part number,
  PO, customer, invoice number or comment, pick one customer, or show only Late, Due this
  week or Needs review cards. Long-press a card and drag it to another column to finish the
  operation and move it, or just move it, with the same rules as Windows. Every move is in the
  card's History and the server's audit log, and **Undo** works for 20 seconds. Travelers and
  drawings open inside the app.
- **Material at the Saw.** Scan a job and a material tag to link them, and record the parts cut.
- **Contacts and Notes.** Add a client or supplier and the person you're talking with, and
  read or add client notes.

Not yet: the Windows board's **Parts Cut** prompt when finishing a Saw or Inspection
operation (use Material at the Saw instead), iPhone (the `ios` folder is Flutter's untested
template) and automatic updates (install each new APK by hand).

## Installing a tester build

1. The phone needs Android 7.0 or newer and a camera, and must reach the shop server: on the
   shop Wi-Fi, or from outside as in the server guide's
   [Working from outside the shop](../../docs/linux-server-install.md#working-from-outside-the-shop-tailscale).
2. On the phone, open the release page and download `OpenERP-Android-<version>.apk`. To check
   the download, compare its SHA-256 with the line in the release's `SHA256SUMS.txt`.
3. Open the file. Android asks to allow installs from the browser ("Install unknown apps");
   allow it for this install, then install.
4. Open **Open ERP**, tap **Scan Connection Code** and sign in.

**A phone with a development build** (installed from a PC with `flutter run` or
`flutter install`) must uninstall it first. Android only installs an update signed with the
same key, and development builds use that PC's debug key. Uninstalling removes only the saved
server and sign-in.

## Development

Needs Flutter (stable channel) and the Android SDK (Android Studio installs it). From this
folder:

```powershell
flutter pub get
flutter analyze
flutter test
flutter run
```

These tests are not part of `tests/run_parallel.py`; run them separately before a commit that
changes the app.

## Release key

Tester builds are signed with Open ERP's release key. It never goes in git:

- `%USERPROFILE%\.open-erp\android\open-erp-release.jks` is the key, and `key.properties` beside
  it holds its alias and password.
- On the PC that builds releases, copy `key.properties` to `clients/mobile/android/key.properties`
  (git-ignored). `android/app/build.gradle.kts` signs release builds with it.
- **Back up both files together**, offline. If the key is lost, testers have to uninstall to get
  any later version. If it leaks, someone else could sign an "update".

Without `key.properties`, release builds fall back to the debug key. That is fine for your own
phone; never publish it.

## Making a release

1. Raise `version:` in `pubspec.yaml`. The number after `+` (Android's version code) must go up
   for every release, or phones refuse the update.
2. Run `flutter analyze` and `flutter test`, then commit.
3. `flutter build apk --release`, then copy `build/app/outputs/flutter-apk/app-release.apk` to
   `OpenERP-Android-<version>.apk`.
4. Check the signer: `apksigner verify --print-certs OpenERP-Android-<version>.apk` (from the
   Android SDK's `build-tools`, with `JAVA_HOME` set to Android Studio's `jbr` folder) must show
   `CN=Open ERP, O=Open ERP` with SHA-256 digest
   `d1b13750a3fe9d74caf378534690dcd5466311ada5c50fc178a336d2e8884470`.
5. Attach the APK and its `SHA256SUMS.txt` line to the Open ERP release in
   [Open-ERP-Downloads](https://github.com/tjd10684-bit/Open-ERP-Downloads) (see
   [packaging/README.md](../../packaging/README.md#publishing-the-source-agpl-30)). The source is
   the tagged commit, whose source zip includes this folder.
