import 'dart:convert';

import 'package:shared_preferences/shared_preferences.dart';

import 'api/certificates.dart';
import 'api/connection_code.dart';

/// The shop server this phone trusts: its address and certificate authority, never a password.
class ServerProfile {
  const ServerProfile({required this.server, required this.authority, this.username = ''});

  final String server;

  /// The shop's certificate authority (PEM), checked against a connection code before it was saved.
  final String authority;

  /// The last username that signed in here, to fill in next time.
  final String username;

  ServerProfile withUsername(String value) => ServerProfile(server: server, authority: authority, username: value);

  Map<String, String> toJson() => {'server': server, 'authority': authority, 'username': username};

  /// Null for anything damaged or hand-edited, so the person is asked for a connection code again.
  static ServerProfile? fromJson(Object? data) {
    if (data is! Map || data['server'] is! String || data['authority'] is! String) {
      return null;
    }
    try {
      final server = serverOrigin(data['server'] as String);
      certificateDer(data['authority'] as String);
      return ServerProfile(
        server: server,
        authority: data['authority'] as String,
        username: data['username'] is String ? data['username'] as String : '',
      );
    } on FormatException {
      return null;
    }
  }
}

class ServerProfileStore {
  static const _key = 'open_erp.server_profile.v1';

  Future<ServerProfile?> load() async {
    final text = (await SharedPreferences.getInstance()).getString(_key);
    if (text == null) {
      return null;
    }
    try {
      return ServerProfile.fromJson(jsonDecode(text));
    } on FormatException {
      return null;
    }
  }

  Future<void> save(ServerProfile profile) async {
    await (await SharedPreferences.getInstance()).setString(_key, jsonEncode(profile.toJson()));
  }

  Future<void> forget() async {
    await (await SharedPreferences.getInstance()).remove(_key);
  }
}
