import 'package:flutter/services.dart';
import 'package:material_ui/material_ui.dart';

void runKeyboardProbe() {
  runApp(
    const MaterialApp(debugShowCheckedModeBanner: false, home: KeyboardProbe()),
  );
}

class KeyboardProbe extends StatefulWidget {
  const KeyboardProbe({super.key});

  @override
  State<KeyboardProbe> createState() => _KeyboardProbeState();
}

class _KeyboardProbeState extends State<KeyboardProbe> {
  final _events = <String>[];

  @override
  void initState() {
    super.initState();
    HardwareKeyboard.instance.addHandler(_onKey);
  }

  bool _onKey(KeyEvent event) {
    if (!mounted) {
      return false;
    }
    final keyboard = HardwareKeyboard.instance;
    setState(() {
      _events.insert(
        0,
        '${event.runtimeType}: logical=${event.logicalKey.keyLabel} '
        '(0x${event.logicalKey.keyId.toRadixString(16)}) '
        'physical=0x${event.physicalKey.usbHidUsage.toRadixString(16)} '
        'Shift=${keyboard.isShiftPressed} Ctrl=${keyboard.isControlPressed} '
        'synthesized=${event.synthesized}',
      );
      if (_events.length > 25) {
        _events.removeLast();
      }
    });
    return false;
  }

  @override
  void dispose() {
    HardwareKeyboard.instance.removeHandler(_onKey);
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('Otzaria custom engine — local keyboard check'),
      ),
      body: Padding(
        padding: const EdgeInsets.all(20),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            const SelectableText(
              'Flutter ${String.fromEnvironment('PROBE_SDK_VERSION')} custom test engine '
              '(${String.fromEnvironment('PROBE_ARCH')})\n'
              'Official engine: ${String.fromEnvironment('PROBE_ENGINE_REVISION')}\n'
              'Custom build: ${String.fromEnvironment('PROBE_BUILD_COMMIT')}',
            ),
            const SizedBox(height: 12),
            const Text(
              'Test normal Ctrl+V, then Win+V and select a clipboard item. '
              'Try left/right Shift selection, release Shift, and continue typing. '
              'Try keypad arrows/Home/End with NumLock off and digits with NumLock on.\n'
              'בדקו הדבקה רגילה והדבקה מהיסטוריית הלוח, שני מקשי Shift והמקשים בלוח המספרים.\n'
              'Text and key names stay in this window. No clipboard contents or key events are saved or uploaded.',
            ),
            const SizedBox(height: 12),
            const TextField(
              autofocus: true,
              maxLines: 3,
              textDirection: TextDirection.ltr,
              decoration: InputDecoration(
                border: OutlineInputBorder(),
                labelText: 'English input',
              ),
            ),
            const SizedBox(height: 12),
            const TextField(
              maxLines: 3,
              textDirection: TextDirection.rtl,
              decoration: InputDecoration(
                border: OutlineInputBorder(),
                labelText: 'טקסט בעברית',
              ),
            ),
            const SizedBox(height: 8),
            Row(
              children: [
                const Expanded(
                  child: Text('Latest key events (most recent first)'),
                ),
                TextButton(
                  onPressed: () => setState(_events.clear),
                  child: const Text('Clear events'),
                ),
              ],
            ),
            Expanded(
              child: ListView.builder(
                itemCount: _events.length,
                itemBuilder: (context, index) => Text(_events[index]),
              ),
            ),
          ],
        ),
      ),
    );
  }
}
