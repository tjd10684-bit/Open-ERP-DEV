/// Material at the saw: link a job to a material tag and record parts cut, through existing server routes.
///
/// The server parses the scans and repeats every check when saving (see the erp-api README, "Phone
/// certificate at the saw"), so this only sends what the camera read and shows what comes back.
library;

import 'api_client.dart';

String _text(Map data, String key) => data[key] is String ? data[key] as String : '';
int? _count(Object? value) => value is int ? value : null;

class CertificateLink {
  const CertificateLink({
    required this.certificateId,
    required this.certNumber,
    required this.heatNumber,
    required this.material,
    required this.attachedAt,
    required this.attachedBy,
  });

  factory CertificateLink.fromJson(Map data) => CertificateLink(
        certificateId: _text(data, 'certificate_id'),
        certNumber: _text(data, 'cert_number'),
        heatNumber: _text(data, 'heat_number'),
        material: _text(data, 'material'),
        attachedAt: _text(data, 'attached_at'),
        attachedBy: _text(data, 'attached_by_name'),
      );

  final String certificateId;
  final String certNumber;
  final String heatNumber;
  final String material;
  final String attachedAt;
  final String attachedBy;
}

class TravelerInfo {
  const TravelerInfo({
    required this.scan,
    required this.jobId,
    required this.recordId,
    required this.partNumber,
    required this.revision,
    required this.quantity,
    required this.dueDate,
    required this.customer,
    required this.poNumber,
    required this.link,
  });

  factory TravelerInfo.fromJson(String scan, Object? data) {
    if (data is! Map || data['job_id'] is! String || data['record_id'] is! String) {
      throw const ApiException('The server returned an invalid traveler.');
    }
    final link = data['certificate_link'];
    return TravelerInfo(
      scan: scan,
      jobId: data['job_id'] as String,
      recordId: data['record_id'] as String,
      partNumber: _text(data, 'part_number'),
      revision: _text(data, 'revision'),
      quantity: _count(data['quantity']) ?? 0,
      dueDate: _text(data, 'due_date'),
      customer: _text(data, 'customer'),
      poNumber: _text(data, 'po_number'),
      link: link is Map ? CertificateLink.fromJson(link) : null,
    );
  }

  /// What the camera read; the server parses it again when saving.
  final String scan;
  final String jobId;

  /// The PO line (or component job) the job's inspection is kept for.
  final String recordId;
  final String partNumber;
  final String revision;
  final int quantity;
  final String dueDate;
  final String customer;
  final String poNumber;

  /// The material tag already linked to this job, if any.
  final CertificateLink? link;

  TravelerInfo withLink(CertificateLink value) => TravelerInfo(
        scan: scan,
        jobId: jobId,
        recordId: recordId,
        partNumber: partNumber,
        revision: revision,
        quantity: quantity,
        dueDate: dueDate,
        customer: customer,
        poNumber: poNumber,
        link: value,
      );
}

class MaterialInfo {
  const MaterialInfo({
    required this.scan,
    required this.certificateId,
    required this.certNumber,
    required this.heatNumber,
    required this.material,
    required this.supplier,
    required this.version,
  });

  factory MaterialInfo.fromJson(String scan, Object? data) {
    if (data is! Map || data['certificate_id'] is! String || data['certificate_version'] is! String) {
      throw const ApiException('The server returned an invalid material tag.');
    }
    return MaterialInfo(
      scan: scan,
      certificateId: data['certificate_id'] as String,
      certNumber: _text(data, 'cert_number'),
      heatNumber: _text(data, 'heat_number'),
      material: _text(data, 'material'),
      supplier: _text(data, 'supplier'),
      version: data['certificate_version'] as String,
    );
  }

  final String scan;
  final String certificateId;
  final String certNumber;
  final String heatNumber;
  final String material;
  final String supplier;

  /// The certificate as reviewed; saving fails if the office changes it in between.
  final String version;
}

/// A job's hand counts, kept in its Quality Builder inspection file.
class HandCounts {
  const HandCounts({required this.path, required this.sha256, required this.partsCut, required this.finishedPieces});

  /// The inspection file and the version read, so a save can't overwrite someone else's count.
  final String path;
  final String sha256;
  final int? partsCut;
  final int? finishedPieces;
}

/// The server calls the saw screen makes; a fake stands in for it in tests.
abstract interface class SawService {
  Future<TravelerInfo> lookupTraveler(String scan);
  Future<MaterialInfo> lookupMaterial(String scan);

  /// Null when the job has no Quality Builder inspection yet.
  Future<HandCounts?> counts(TravelerInfo traveler);
  Future<CertificateLink> attach(TravelerInfo traveler, MaterialInfo material);
  Future<HandCounts> saveCounts(TravelerInfo traveler, HandCounts current, int partsCut);
}

class SawApi implements SawService {
  const SawApi(this.client);

  final ApiClient client;

  @override
  Future<TravelerInfo> lookupTraveler(String scan) async =>
      TravelerInfo.fromJson(scan, await client.post('/v1/job-certificates/lookup-traveler', {'scan': scan}));

  @override
  Future<MaterialInfo> lookupMaterial(String scan) async =>
      MaterialInfo.fromJson(scan, await client.post('/v1/job-certificates/lookup-certificate', {'scan': scan}));

  @override
  Future<HandCounts?> counts(TravelerInfo traveler) async {
    final job = await client.get('/v1/jobs/${Uri.encodeComponent(traveler.jobId)}');
    final partBuild = job is Map ? job['part_build_id'] : null;
    if (partBuild is! String || partBuild.isEmpty) {
      return null;
    }
    final data = await client.post('/v1/inspection-jobs/linked-counts', {
      'part_build_id': partBuild,
      'part_number': traveler.partNumber,
      'revision': traveler.revision,
      'po_number': traveler.poNumber,
      'line_id': traveler.recordId,
      'customer': traveler.customer,
    });
    if (data == null) {
      return null;
    }
    final counts = data is Map ? data['counts'] : null;
    if (data is! Map || data['path'] is! String || data['sha256'] is! String || counts is! Map) {
      throw const ApiException('The server returned invalid counts.');
    }
    return HandCounts(
      path: data['path'] as String,
      sha256: data['sha256'] as String,
      partsCut: _count(counts['parts_cut']),
      finishedPieces: _count(counts['finished_pieces']),
    );
  }

  @override
  Future<CertificateLink> attach(TravelerInfo traveler, MaterialInfo material) async {
    final data = await client.post('/v1/job-certificates', {
      'traveler_scan': traveler.scan,
      'certificate_scan': material.scan,
      'certificate_version': material.version,
    });
    final link = data is Map ? data['certificate_link'] : null;
    if (link is! Map) {
      throw const ApiException('The server returned an invalid material link.');
    }
    return CertificateLink.fromJson(link);
  }

  @override
  Future<HandCounts> saveCounts(TravelerInfo traveler, HandCounts current, int partsCut) async {
    final data = await client.request('PUT', '/v1/inspection-jobs/counts', body: {
      'path': current.path,
      // Finished pieces are counted elsewhere; send them back unchanged.
      'counts': {'parts_cut': partsCut, 'finished_pieces': current.finishedPieces},
      'expected_sha256': current.sha256,
      'line_id': traveler.recordId,
    });
    if (data is! Map || data['path'] is! String || data['sha256'] is! String) {
      throw const ApiException('The server returned an invalid save.');
    }
    return HandCounts(
      path: data['path'] as String,
      sha256: data['sha256'] as String,
      partsCut: partsCut,
      finishedPieces: current.finishedPieces,
    );
  }
}
