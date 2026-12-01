import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';
import 'dart:ui' as ui;

import 'package:flutter/foundation.dart' show FlutterExceptionHandler;
import 'package:flutter/scheduler.dart';
import 'package:flutter/widgets.dart';

void runImageUploadProbe(String outputPath) {
  WidgetsFlutterBinding.ensureInitialized();
  runApp(_ImageUploadProbe(outputPath: outputPath));
}

class _ImageUploadProbe extends StatefulWidget {
  const _ImageUploadProbe({required this.outputPath});

  final String outputPath;

  @override
  State<_ImageUploadProbe> createState() => _ImageUploadProbeState();
}

class _ImageUploadProbeState extends State<_ImageUploadProbe>
    with SingleTickerProviderStateMixin {
  static const _duration = Duration(seconds: 25);
  static const _workers = 4;
  static const _side = 512;
  final _clock = Stopwatch();
  final _images = <ui.Image?>[null, null, null, null];
  final _decoded = <int>[0, 0, 0, 0];
  final _errors = <String>[];
  late final Ticker _ticker;
  var _frames = 0;
  var _renderedFrames = 0;
  var _stopping = false;
  FlutterExceptionHandler? _previousErrorHandler;

  @override
  void initState() {
    super.initState();
    _previousErrorHandler = FlutterError.onError;
    FlutterError.onError = (details) {
      _errors.add(details.exceptionAsString());
      FlutterError.presentError(details);
    };
    _ticker = createTicker((_) {
      _frames++;
      setState(() {});
    });
    SchedulerBinding.instance.addTimingsCallback(_onFrameTimings);
    WidgetsBinding.instance.addPostFrameCallback((_) {
      _clock.start();
      _ticker.start();
      unawaited(_measure());
    });
  }

  void _onFrameTimings(List<ui.FrameTiming> timings) {
    if (_clock.isRunning) _renderedFrames += timings.length;
  }

  Future<void> _decode(int worker) async {
    final pixels = Uint8List(_side * _side * 4);
    for (var offset = 0; offset < pixels.length; offset += 4) {
      pixels[offset] = (offset ~/ 4) % 251;
      pixels[offset + 1] = (offset ~/ (_side * 4)) % 251;
      pixels[offset + 2] = worker * 60;
      pixels[offset + 3] = 255;
    }
    while (!_stopping && _clock.elapsed < _duration) {
      ui.ImmutableBuffer? buffer;
      ui.ImageDescriptor? descriptor;
      ui.Codec? codec;
      try {
        pixels[0] = _decoded[worker] % 256;
        buffer = await ui.ImmutableBuffer.fromUint8List(pixels);
        descriptor = ui.ImageDescriptor.raw(
          buffer,
          width: _side,
          height: _side,
          rowBytes: _side * 4,
          pixelFormat: ui.PixelFormat.rgba8888,
        );
        codec = await descriptor.instantiateCodec();
        final frame = await codec.getNextFrame();
        final previous = _images[worker];
        _images[worker] = frame.image;
        _decoded[worker]++;
        // Keep the previous image alive until the next UI frame is submitted.
        await SchedulerBinding.instance.endOfFrame;
        previous?.dispose();
      } catch (error, stack) {
        _errors.add('$error\n$stack');
        _stopping = true;
      } finally {
        codec?.dispose();
        descriptor?.dispose();
        buffer?.dispose();
      }
    }
  }

  Future<void> _measure() async {
    await Future.wait([
      for (var worker = 0; worker < _workers; worker++) _decode(worker),
    ]);
    await Future<void>.delayed(const Duration(milliseconds: 200));
    _stopping = true;
    _clock.stop();
    _ticker.stop();
    final passed =
        _errors.isEmpty &&
        _clock.elapsed >= _duration &&
        _renderedFrames >= 60 &&
        _decoded.every((count) => count >= 30);
    final result = <String, Object>{
      'schemaVersion': 1,
      'scenario': 'concurrent-raw-image-decode-and-render',
      'passed': passed,
      'durationMillis': _clock.elapsedMilliseconds,
      'minimumDurationMillis': _duration.inMilliseconds,
      'workers': _workers,
      'imageWidth': _side,
      'imageHeight': _side,
      'animationTicks': _frames,
      'renderedFrames': _renderedFrames,
      'decodedImagesPerWorker': _decoded,
      'errors': _errors,
      'engineRevision': const String.fromEnvironment('PROBE_ENGINE_REVISION'),
      'engineSourceCommit': const String.fromEnvironment('PROBE_BUILD_COMMIT'),
      'architecture': const String.fromEnvironment('PROBE_ARCH'),
      'scope': 'Synthetic image upload stress on this runner; not a guarantee for other GPU drivers.',
    };
    await File(widget.outputPath)
        .writeAsString(jsonEncode(result), flush: true);
    exit(passed ? 0 : 1);
  }

  @override
  void dispose() {
    _stopping = true;
    _ticker.dispose();
    SchedulerBinding.instance.removeTimingsCallback(_onFrameTimings);
    FlutterError.onError = _previousErrorHandler;
    for (final image in _images) {
      image?.dispose();
    }
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return Directionality(
      textDirection: TextDirection.ltr,
      child: CustomPaint(
        painter: _ImagePainter(_images, _frames),
        child: const SizedBox.expand(),
      ),
    );
  }
}

class _ImagePainter extends CustomPainter {
  _ImagePainter(this.images, this.frame);

  final List<ui.Image?> images;
  final int frame;

  @override
  void paint(Canvas canvas, Size size) {
    canvas.drawColor(const Color(0xff1a1a1a), BlendMode.src);
    for (var index = 0; index < images.length; index++) {
      final image = images[index];
      if (image == null) continue;
      final x = (index % 2) * size.width / 2;
      final y = (index ~/ 2) * size.height / 2;
      final shift = (frame % 60) / 60 * 12;
      canvas.drawImageRect(
        image,
        Rect.fromLTWH(0, 0, image.width.toDouble(), image.height.toDouble()),
        Rect.fromLTWH(
          x + shift,
          y + shift,
          size.width / 2 - 12,
          size.height / 2 - 12,
        ),
        Paint()..filterQuality = FilterQuality.medium,
      );
    }
  }

  @override
  bool shouldRepaint(_ImagePainter oldDelegate) => true;
}
