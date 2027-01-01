import 'dart:convert';
import 'dart:io';

typedef Handler = (int, Object?, Map<String, String>) Function(HttpRequest request, Object? body);

/// A local HTTPS server standing in for the shop server, recording what the app sent.
class FakeServer {
  FakeServer._(this._server, this._handler);

  static Future<FakeServer> start(SecurityContext context, Handler handler) async {
    final server = FakeServer._(await HttpServer.bindSecure(InternetAddress.loopbackIPv4, 0, context), handler);
    server._server.listen(server._answer);
    return server;
  }

  final HttpServer _server;
  final Handler _handler;
  final requests = <(String, String, HttpHeaders, Object?)>[];

  String get url => 'https://127.0.0.1:${_server.port}';

  /// `METHOD /path` of each request, in order.
  List<String> get calls => [for (final (method, path, _, _) in requests) '$method $path'];

  /// The JSON body of the first request to [path].
  Object? bodyOf(String path) => requests.firstWhere((request) => request.$2 == path).$4;

  Future<void> _answer(HttpRequest request) async {
    final text = await utf8.decoder.bind(request).join();
    Object? body;
    try {
      body = text.isEmpty ? null : jsonDecode(text);
    } on FormatException {
      body = text; // A file's contents, not JSON.
    }
    requests.add((request.method, request.uri.path, request.headers, body));
    final (status, json, headers) = _handler(request, body);
    request.response.statusCode = status;
    headers.forEach(request.response.headers.set);
    if (json is List<int>) {
      // A file, as the document routes send one.
      request.response.headers.contentType = ContentType('application', 'pdf');
      request.response.add(json);
    } else if (json != null || status == 200) {
      request.response.headers.contentType = ContentType.json;
      request.response.write(jsonEncode(json));
    }
    await request.response.close();
  }

  Future<void> close() => _server.close(force: true);
}
